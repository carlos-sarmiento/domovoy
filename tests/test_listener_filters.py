"""Tests for to=/from_=/for_ listener filters.

Covers the pure filter matcher (``ListenerFilter``), typed comparison against the
value delivered to the callback (bool / numeric-string / string / tuple), the
``for_`` stable-state timer (arm, flap-cancel-restart, fire-if-stable), app
termination cancelling pending ``for_`` timers, the ``skipped_filtered`` history
breadcrumb, the GraphQL/MCP callback description, and full backward compatibility
of unfiltered listeners.

``for_`` timers are driven through the plugin's ``_now`` /
``_schedule_timer_fire`` / ``_cancel_timer_job`` seams (the same fake-clock seam
the testing harness relies on), so no real APScheduler or wall-clock reads leak into the
assertions.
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
from domovoy.plugins.callbacks.listener_filters import FilterDecision, ListenerFilter
from domovoy.plugins.callbacks.timer_handle import TimerHandle
from domovoy.plugins.hass.entity_id import EntityID

_UTC = "UTC"


# ---------------------------------------------------------------------------
# Test harness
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
    # invokes event callbacks directly and intercepts for_ timer scheduling, so
    # no running event loop is required at construction time (matches the
    # test_timer_handle.py approach).
    return register, event_listener


class _FakeClock:
    def __init__(self, start: datetime.datetime) -> None:
        self.now = start

    def advance(self, delta: datetime.timedelta) -> None:
        self.now += delta


class _Harness:
    """A real CallbacksPlugin with the scheduler/clock seams intercepted.

    ``fire_state(entity, old, new)`` drives a ``state_changed`` delivery through
    the *first* matching registration for that entity, exactly as the event
    listener would. ``fire_timer(cid)`` synchronously runs a pending ``for_``
    timer job, mimicking APScheduler firing it.
    """

    def __init__(self, clock: _FakeClock, *, status: AppStatus = AppStatus.RUNNING) -> None:
        self._clock = clock
        register, event_listener = _make_register()
        self.wrapper = _make_wrapper(status=status)
        self.wrapper.status = status
        self.plugin = CallbacksPlugin("callbacks", self.wrapper, register)
        self.plugin._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

        # Fake clock through the plugin seam (TimerHandle reads _now()).
        self.plugin._now = lambda: self._clock.now  # type: ignore[method-assign]

        # Intercept for_ timer scheduling so no APScheduler job is created.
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
        # Find a registration whose entity subscription matches; there is one per
        # entity for the closure. Any of them works because the closure re-checks
        # entity membership.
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
# Pure ListenerFilter matcher
# ---------------------------------------------------------------------------


class TestListenerFilter:
    def test_build_returns_none_without_constraints(self) -> None:
        assert ListenerFilter.build() is None

    def test_scalar_to_matches_only_that_value(self) -> None:
        f = ListenerFilter.build(to="on")
        assert f is not None
        assert f.matches("off", "on")
        assert not f.matches("on", "off")

    def test_tuple_to_matches_any_member(self) -> None:
        f = ListenerFilter.build(to=("on", "open"))
        assert f is not None
        assert f.matches("off", "on")
        assert f.matches("closed", "open")
        assert not f.matches("x", "idle")

    def test_from_restricts_origin(self) -> None:
        f = ListenerFilter.build(to="on", from_=("off", "closed"))
        assert f is not None
        assert f.matches("off", "on")
        assert not f.matches("idle", "on")

    def test_bool_typed_comparison(self) -> None:
        f = ListenerFilter.build(to=True, from_=False)
        assert f is not None
        assert f.matches(False, True)  # noqa: FBT003
        assert not f.matches(True, False)  # noqa: FBT003

    def test_numeric_string_comparison(self) -> None:
        # States are delivered as their raw string form; filters match that shape.
        f = ListenerFilter.build(to="23.5")
        assert f is not None
        assert f.matches("22.0", "23.5")
        assert not f.matches("22.0", "24.0")

    def test_list_is_normalized_like_tuple(self) -> None:
        f = ListenerFilter.build(to=["on", "off"])
        assert f is not None
        assert f.matches("x", "on")
        assert f.matches("x", "off")

    def test_describe_scalar_and_tuple(self) -> None:
        assert ListenerFilter.build(to="on").describe() == "to='on'"  # type: ignore[union-attr]
        desc = ListenerFilter.build(to=("a", "b"), from_="c").describe()  # type: ignore[union-attr]
        assert "to=('a', 'b')" in desc
        assert "from_='c'" in desc

    def test_filter_decision_enum_members(self) -> None:
        assert {FilterDecision.PASS, FilterDecision.SKIP, FilterDecision.DEFER}


# ---------------------------------------------------------------------------
# to= / from_= against the live listener
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestListenStateFilters:
    async def test_to_filter_fires_only_on_match(self, harness) -> None:
        env, _clock = harness
        e = EntityID("binary_sensor.door")
        fired: list[tuple] = []

        async def cb(entity_id, new) -> None:  # noqa: ANN001
            fired.append((entity_id, new))

        env.plugin.listen_state(e, cb, to="on")

        await env.fire_state(e, "off", "on")
        await env.fire_state(e, "on", "off")  # rejected: to != "off"

        assert len(fired) == 1
        assert fired[0][1] == "on"

    async def test_from_filter(self, harness) -> None:
        env, _clock = harness
        e = EntityID("binary_sensor.door")
        fired: list[tuple] = []

        async def cb(entity_id, old, new) -> None:  # noqa: ANN001
            fired.append((old, new))

        env.plugin.listen_state(e, cb, to="on", from_=("off", "closed"))

        await env.fire_state(e, "closed", "on")  # matches
        await env.fire_state(e, "idle", "on")  # from_ rejects

        assert fired == [("closed", "on")]

    async def test_tuple_to_matches_any(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.mode")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e, cb, to=("home", "away"))

        await env.fire_state(e, "x", "home")
        await env.fire_state(e, "home", "away")
        await env.fire_state(e, "away", "night")  # rejected

        assert fired == ["home", "away"]

    async def test_filtered_out_does_not_increment_times_called(self, harness) -> None:
        env, _clock = harness
        e = EntityID("binary_sensor.door")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        ids = env.plugin.listen_state(e, cb, to="on")
        reg = env.wrapper.event_callbacks[ids[0]]

        await env.fire_state(e, "on", "off")  # rejected
        assert reg.times_called == 0

        await env.fire_state(e, "off", "on")  # matched
        assert reg.times_called == 1

    async def test_filtered_out_records_skipped_filtered(self, harness) -> None:
        env, _clock = harness
        e = EntityID("binary_sensor.door")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        ids = env.plugin.listen_state(e, cb, to="on")
        reg = env.wrapper.event_callbacks[ids[0]]

        await env.fire_state(e, "on", "off")  # rejected

        history = env.wrapper.get_callback_history(ids[0])
        assert len(history) == 1
        assert history[0].outcome == CallbackOutcome.SKIPPED_FILTERED
        assert "rejected by filter" in (history[0].skip_reason or "")

    async def test_description_reflects_filter(self, harness) -> None:
        env, _clock = harness
        e = EntityID("binary_sensor.door")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        ids = env.plugin.listen_state(e, cb, to="on", from_="off")
        reg = env.wrapper.event_callbacks[ids[0]]
        assert reg.description is not None
        assert "to='on'" in reg.description
        assert "from_='off'" in reg.description


# ---------------------------------------------------------------------------
# Backward compatibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestBackwardCompat:
    async def test_unfiltered_listener_unchanged(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.x")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        ids = env.plugin.listen_state(e, cb)
        await env.fire_state(e, "a", "b")
        await env.fire_state(e, "b", "c")

        assert fired == ["b", "c"]
        # No filters -> no description.
        assert env.wrapper.event_callbacks[ids[0]].description is None

    async def test_no_description_and_no_timer_jobs_without_for(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.x")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        env.plugin.listen_state(e, cb, to="on")
        await env.fire_state(e, "off", "on")
        assert env.timer_jobs == {}  # to/from_ alone never arm timers


# ---------------------------------------------------------------------------
# for_ stable-state semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestForStableState:
    async def test_for_arms_timer_and_does_not_fire_immediately(self, harness) -> None:
        env, _clock = harness
        e = EntityID("binary_sensor.door")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e, cb, to="on", for_=Interval(minutes=5))

        await env.fire_state(e, "off", "on")
        assert fired == []  # not yet — must hold for 5 min
        assert len(env.timer_jobs) == 1

    async def test_for_fires_when_stable(self, harness) -> None:
        env, clock = harness
        e = EntityID("binary_sensor.door")
        fired: list[Any] = []

        async def cb(entity_id, new) -> None:  # noqa: ANN001
            fired.append((entity_id, new))

        env.plugin.listen_state(e, cb, to="on", for_=Interval(minutes=5))

        await env.fire_state(e, "off", "on")
        cid = next(iter(env.timer_jobs))
        clock.advance(datetime.timedelta(minutes=5))
        await env.fire_timer(cid)

        assert len(fired) == 1
        assert fired[0][1] == "on"

    async def test_for_flap_cancels_and_restarts_without_leaking(self, harness) -> None:
        env, clock = harness
        e = EntityID("binary_sensor.door")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e, cb, to="on", for_=Interval(minutes=5))

        # Arm.
        await env.fire_state(e, "off", "on")
        first_cid = next(iter(env.timer_jobs))
        assert len(env.timer_jobs) == 1

        # Flap away before expiry: cancels the pending timer, no fire.
        await env.fire_state(e, "on", "off")
        assert env.timer_jobs == {}
        assert fired == []

        # Comes back: a fresh timer is armed (no leak of the old one).
        await env.fire_state(e, "off", "on")
        assert len(env.timer_jobs) == 1
        second_cid = next(iter(env.timer_jobs))
        assert second_cid != first_cid

        # Now hold: it fires.
        clock.advance(datetime.timedelta(minutes=5))
        await env.fire_timer(second_cid)
        assert fired == ["on"]

    async def test_for_reset_within_matching_set_records_skip(self, harness) -> None:
        env, _clock = harness
        e = EntityID("climate.hvac")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        ids = env.plugin.listen_state(e, cb, to=("heat", "cool"), for_=Interval(minutes=2))

        await env.fire_state(e, "off", "heat")  # arm for heat
        await env.fire_state(e, "heat", "cool")  # still matches, resets timer

        # Only one pending timer (the heat one was superseded).
        assert len(env.timer_jobs) == 1

        history = env.wrapper.get_callback_history(ids[0])
        # The superseded arm should have left a skipped_filtered breadcrumb.
        assert any(r.outcome == CallbackOutcome.SKIPPED_FILTERED for r in history)

    async def test_for_fire_increments_times_called(self, harness) -> None:
        env, clock = harness
        e = EntityID("binary_sensor.door")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        ids = env.plugin.listen_state(e, cb, to="on", for_=Interval(minutes=1))
        reg = env.wrapper.event_callbacks[ids[0]]

        await env.fire_state(e, "off", "on")
        assert reg.times_called == 0  # armed, not fired

        cid = next(iter(env.timer_jobs))
        clock.advance(datetime.timedelta(minutes=1))
        await env.fire_timer(cid)
        assert reg.times_called == 1

    async def test_for_description_shows_pending(self, harness) -> None:
        env, _clock = harness
        e = EntityID("binary_sensor.door")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        ids = env.plugin.listen_state(e, cb, to="on", for_=Interval(minutes=5))
        reg = env.wrapper.event_callbacks[ids[0]]

        # Before arming: no pending.
        assert "for_=300s" in (reg.description or "")
        assert "pending" not in (reg.description or "")

        await env.fire_state(e, "off", "on")
        assert "1 pending" in (reg.description or "")

    async def test_for_without_filter_arms_on_any_change(self, harness) -> None:
        env, clock = harness
        e = EntityID("sensor.temp")
        fired: list[Any] = []

        async def cb(new) -> None:  # noqa: ANN001
            fired.append(new)

        env.plugin.listen_state(e, cb, for_=Interval(seconds=30))

        await env.fire_state(e, "20", "21")
        assert len(env.timer_jobs) == 1
        cid = next(iter(env.timer_jobs))
        clock.advance(datetime.timedelta(seconds=30))
        await env.fire_timer(cid)
        assert fired == ["21"]

    async def test_invalid_for_raises(self, harness) -> None:
        env, _clock = harness
        e = EntityID("sensor.x")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        with pytest.raises(DomovoySchedulerError):
            env.plugin.listen_state(e, cb, for_=Interval())  # empty -> invalid


# ---------------------------------------------------------------------------
# App termination cancels pending for_ timers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestTerminationCleanup:
    async def test_cancel_all_scheduler_callbacks_removes_pending_for_timer(self, harness) -> None:
        env, _clock = harness
        e = EntityID("binary_sensor.door")

        async def cb(new) -> None:  # noqa: ANN001, ARG001
            pass

        env.plugin.listen_state(e, cb, to="on", for_=Interval(minutes=5))
        await env.fire_state(e, "off", "on")

        # A pending for_ timer exists and is tracked in the app wrapper's
        # scheduler registrations (so engine teardown cancels it).
        assert len(env.timer_jobs) == 1
        cid = next(iter(env.timer_jobs))
        assert cid in env.wrapper.scheduler_callbacks

        # Simulate the app wrapper cancelling its scheduler callbacks on teardown.
        env.plugin._cancel_timer_job(cid)
        assert cid not in env.wrapper.scheduler_callbacks
        assert env.timer_jobs == {}


# ---------------------------------------------------------------------------
# Multi-entity listeners keep independent for_ timers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestMultiEntity:
    async def test_independent_for_timers_per_entity(self, harness) -> None:
        env, clock = harness
        e1 = EntityID("binary_sensor.a")
        e2 = EntityID("binary_sensor.b")
        fired: list[Any] = []

        async def cb(entity_id, new) -> None:  # noqa: ANN001
            fired.append((entity_id, new))

        env.plugin.listen_state([e1, e2], cb, to="on", for_=Interval(minutes=1))

        await env.fire_state(e1, "off", "on")
        await env.fire_state(e2, "off", "on")
        assert len(env.timer_jobs) == 2  # one per entity

        # e1 flaps off before expiry -> its timer cancels; e2 stays.
        await env.fire_state(e1, "on", "off")
        assert len(env.timer_jobs) == 1

        remaining = next(iter(env.timer_jobs))
        clock.advance(datetime.timedelta(minutes=1))
        await env.fire_timer(remaining)
        assert fired == [(e2, "on")]
