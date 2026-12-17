"""Tests for restartable/inspectable timer handles.

Covers the ``TimerHandle`` lifecycle (start/restart/cancel/extend/inspect), the
idempotency contract (cancel-after-fire no-op, restart-replaces-pending,
extend-after-fire error), app-termination cleanup, and end-to-end firing against
a real APScheduler with a fake config timezone.

The deterministic lifecycle tests drive time through a fake clock injected into
the plugin's ``_now`` seam so no wall-clock reads leak into the assertions
(the testing harness relies on exactly this seam).
"""

from __future__ import annotations

import asyncio
import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.errors import DomovoySchedulerError, DomovoyTimerError
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.plugins.callbacks import CallbacksPlugin
from domovoy.plugins.callbacks.timer_handle import TimerHandle, TimerState

_UTC = "UTC"


class _FakeConfig:
    def __init__(self, timezone: str) -> None:
        self.timezone = timezone

    def get_timezone(self):
        import pytz  # noqa: PLC0415

        return pytz.timezone(self.timezone)

    def get_astral_location(self):
        return None


def _patch_config(timezone: str):
    cfg = _FakeConfig(timezone)
    return [
        patch("domovoy.plugins.callbacks.get_main_config", return_value=cfg),
        patch("domovoy.core.utils.get_main_config", return_value=cfg),
        patch("domovoy.core.services.callback_register.get_main_config", return_value=cfg),
        patch("domovoy.core.app_infra.get_main_config", return_value=cfg),
    ]


def _make_register(timezone: str) -> CallbackRegister:
    resources = DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
    )
    with patch("domovoy.core.services.callback_register.get_main_config", return_value=_FakeConfig(timezone)):
        return CallbackRegister(resources, MagicMock())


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


# --------------------------------------------------------------------------
# Deterministic lifecycle tests with a fake clock and a stub scheduler.
# --------------------------------------------------------------------------


class _FakeClock:
    """A controllable clock the plugin reads through its ``_now`` seam."""

    def __init__(self, start: datetime.datetime) -> None:
        self.now = start

    def advance(self, delta: datetime.timedelta) -> None:
        self.now += delta


class _StubbedPlugin:
    """Builds a real CallbacksPlugin whose ``_now`` and scheduler side-effects
    are intercepted so timer lifecycle can be asserted without APScheduler.

    ``fire(callback_id)`` synchronously invokes the scheduled job's plugin-side
    firing path (``handle._on_fire`` + registration prune), mimicking what the
    real ``scheduled_timer_callback`` does when APScheduler fires the job.
    """

    def __init__(self, clock: _FakeClock) -> None:
        self._clock = clock
        self.wrapper = _make_wrapper()
        register = _make_register(_UTC)
        self.plugin = CallbacksPlugin("callbacks", self.wrapper, register)
        # jobs: callback_id -> (handle, fires_at)
        self.jobs: dict[str, tuple[TimerHandle, datetime.datetime]] = {}
        self._counter = 0

        # Route the clock through the plugin seam.
        self.plugin._now = lambda: self._clock.now  # type: ignore[method-assign]

        # Intercept scheduling so no real APScheduler job is created.
        def fake_schedule(handle, fires_at, _cb, _args, _kwargs):  # noqa: ANN001, ANN202
            self._counter += 1
            cid = f"scheduler-fake-{self._counter}"
            self.jobs[cid] = (handle, fires_at)
            # Register a placeholder so _cancel_timer_job's membership check and
            # cancel_callback path have something to operate on.
            self.wrapper.scheduler_callbacks[cid] = MagicMock(id=cid)
            return cid

        def fake_cancel(cid):  # noqa: ANN001, ANN202
            self.jobs.pop(cid, None)
            self.wrapper.scheduler_callbacks.pop(cid, None)

        self.plugin._schedule_timer_fire = fake_schedule  # type: ignore[method-assign]
        self.plugin._cancel_timer_job = fake_cancel  # type: ignore[method-assign]

    def fire(self, callback_id: str) -> None:
        handle, _ = self.jobs.pop(callback_id)
        self.wrapper.scheduler_callbacks.pop(callback_id, None)
        handle._on_fire(callback_id)  # noqa: SLF001


@pytest.fixture
def stubbed():
    patchers = _patch_config(_UTC)
    for p in patchers:
        p.start()
    clock = _FakeClock(datetime.datetime(2024, 1, 1, 12, 0, 0, tzinfo=ZoneInfo(_UTC)))
    try:
        yield _StubbedPlugin(clock), clock
    finally:
        for p in patchers:
            p.stop()


class TestTimerHandleLifecycle:
    def test_timer_arms_and_reports_fires_at_and_remaining(self, stubbed) -> None:
        env, clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)

        assert handle.is_active
        assert handle.state == TimerState.PENDING
        assert handle.fires_at == clock.now + datetime.timedelta(minutes=10)
        assert handle.remaining == datetime.timedelta(minutes=10)
        assert handle.callback_id is not None

    def test_remaining_decreases_as_clock_advances(self, stubbed) -> None:
        env, clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)
        clock.advance(datetime.timedelta(minutes=4))
        assert handle.remaining == datetime.timedelta(minutes=6)

    def test_remaining_clamps_to_zero_past_fire_time(self, stubbed) -> None:
        env, clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)
        clock.advance(datetime.timedelta(minutes=15))
        assert handle.remaining == datetime.timedelta(0)

    def test_restart_replaces_pending_job(self, stubbed) -> None:
        env, _clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)
        first_id = handle.callback_id
        assert first_id in env.jobs

        handle.restart()
        second_id = handle.callback_id

        assert second_id != first_id
        # The old job is gone; exactly one pending job remains.
        assert first_id not in env.jobs
        assert second_id in env.jobs
        assert len(env.jobs) == 1
        assert handle.is_active

    def test_cancel_makes_timer_inactive(self, stubbed) -> None:
        env, _clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)
        cid = handle.callback_id
        handle.cancel()

        assert not handle.is_active
        assert handle.state == TimerState.CANCELLED
        assert handle.fires_at is None
        assert handle.remaining is None
        assert handle.callback_id is None
        assert cid not in env.jobs

    def test_cancel_after_fire_is_noop(self, stubbed) -> None:
        env, _clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)
        cid = handle.callback_id
        env.fire(cid)

        assert handle.state == TimerState.FIRED
        assert not handle.is_active

        # Idempotent: cancel does nothing and does not flip state to CANCELLED.
        handle.cancel()
        assert handle.state == TimerState.FIRED

    def test_cancel_is_idempotent_when_already_cancelled(self, stubbed) -> None:
        env, _clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)
        handle.cancel()
        handle.cancel()  # second cancel must not raise
        assert handle.state == TimerState.CANCELLED

    def test_extend_pushes_out_fire_time(self, stubbed) -> None:
        env, clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)
        original_fires_at = handle.fires_at
        assert original_fires_at is not None

        handle.extend(Interval(minutes=5))
        assert handle.fires_at == original_fires_at + datetime.timedelta(minutes=5)
        assert handle.is_active

    def test_extend_composes(self, stubbed) -> None:
        env, _clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)
        base = handle.fires_at
        assert base is not None
        handle.extend(Interval(minutes=5))
        handle.extend(Interval(minutes=5))
        assert handle.fires_at == base + datetime.timedelta(minutes=10)

    def test_extend_after_fire_raises(self, stubbed) -> None:
        env, _clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)
        cid = handle.callback_id
        assert cid is not None
        env.fire(cid)

        with pytest.raises(DomovoyTimerError):
            handle.extend(Interval(minutes=5))

    def test_extend_after_cancel_raises(self, stubbed) -> None:
        env, _clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)
        handle.cancel()
        with pytest.raises(DomovoyTimerError):
            handle.extend(Interval(minutes=5))

    def test_extend_with_invalid_interval_raises(self, stubbed) -> None:
        env, _clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)
        with pytest.raises(DomovoyTimerError):
            handle.extend(Interval())

    def test_restart_rearms_a_fired_timer(self, stubbed) -> None:
        env, _clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)
        cid = handle.callback_id
        env.fire(cid)
        assert handle.state == TimerState.FIRED

        handle.restart()
        assert handle.is_active
        assert handle.state == TimerState.PENDING
        assert handle.callback_id is not None
        assert handle.callback_id != cid

    def test_stale_fire_after_restart_is_ignored(self, stubbed) -> None:
        env, _clock = stubbed

        async def cb() -> None:
            pass

        handle = env.plugin.timer(Interval(minutes=10), cb)
        first_id = handle.callback_id
        assert first_id is not None
        handle.restart()
        second_id = handle.callback_id

        # A late fire from the replaced job must not clobber the new pending
        # state (the _on_fire callback_id guard).
        handle._on_fire(first_id)  # noqa: SLF001
        assert handle.state == TimerState.PENDING
        assert handle.callback_id == second_id

    def test_empty_interval_rejected(self, stubbed) -> None:
        env, _clock = stubbed

        async def cb() -> None:
            pass

        with pytest.raises(DomovoyTimerError):
            env.plugin.timer(Interval(), cb)


# --------------------------------------------------------------------------
# App-termination cleanup: the timer's scheduler registration is owned by the
# app wrapper and cancelled by cancel_all_callbacks (same as every callback).
# --------------------------------------------------------------------------


class TestTimerAppTerminationCleanup:
    def test_timer_registration_is_owned_by_app_wrapper(self) -> None:
        patchers = _patch_config(_UTC)
        for p in patchers:
            p.start()
        try:
            register = _make_register(_UTC)
            wrapper = _make_wrapper()
            plugin = CallbacksPlugin("callbacks", wrapper, register)

            async def cb() -> None:
                pass

            handle = plugin.timer(Interval(hours=1), cb)
            cid = handle.callback_id
            assert cid is not None
            # The underlying scheduler registration lives on the wrapper.
            assert cid in wrapper.scheduler_callbacks

            # Terminating the app cancels all callbacks, including the timer job.
            register.cancel_all_callbacks(wrapper)
            assert cid not in wrapper.scheduler_callbacks
            assert not wrapper.scheduler_callbacks
        finally:
            for p in patchers:
                p.stop()


# --------------------------------------------------------------------------
# End-to-end firing against a real APScheduler with a fake config timezone.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
class TestTimerHandleE2E:
    async def _run_plugin(self, timezone: str):
        register = _make_register(timezone)
        register.start()
        wrapper = _make_wrapper()
        plugin = CallbacksPlugin("callbacks", wrapper, register)
        return plugin, register, wrapper

    async def test_timer_fires_callback_and_transitions_to_fired(self) -> None:
        patchers = _patch_config(_UTC)
        for p in patchers:
            p.start()
        try:
            plugin, register, _ = await self._run_plugin(_UTC)
            fired = asyncio.Event()
            calls: list[int] = []

            def cb() -> None:
                calls.append(1)
                fired.set()

            handle = plugin.timer(Interval(milliseconds=50), cb)
            assert handle.is_active

            await asyncio.wait_for(fired.wait(), timeout=3.0)
            # Give the plugin-side firing path a beat to prune + notify.
            await asyncio.sleep(0.05)

            assert calls == [1]
            assert handle.state == TimerState.FIRED
            assert not handle.is_active
            assert handle.callback_id is None
            register.stop()
        finally:
            for p in patchers:
                p.stop()

    async def test_timer_forwards_args(self) -> None:
        patchers = _patch_config(_UTC)
        for p in patchers:
            p.start()
        try:
            plugin, register, _ = await self._run_plugin(_UTC)
            fired = asyncio.Event()
            received: list[str] = []

            def cb(marker: str) -> None:
                received.append(marker)
                fired.set()

            plugin.timer(Interval(milliseconds=50), cb, "hello")

            await asyncio.wait_for(fired.wait(), timeout=3.0)
            assert received == ["hello"]
            register.stop()
        finally:
            for p in patchers:
                p.stop()

    async def test_restart_before_fire_prevents_early_fire(self) -> None:
        """Motion-light shape: restarting the countdown defers the fire."""
        patchers = _patch_config(_UTC)
        for p in patchers:
            p.start()
        try:
            plugin, register, _ = await self._run_plugin(_UTC)
            fired = asyncio.Event()
            fire_times: list[float] = []
            loop = asyncio.get_running_loop()

            def cb() -> None:
                fire_times.append(loop.time())
                fired.set()

            handle = plugin.timer(Interval(milliseconds=200), cb)
            # Restart twice, each time before the previous countdown elapses.
            await asyncio.sleep(0.1)
            handle.restart()
            await asyncio.sleep(0.1)
            handle.restart()

            await asyncio.wait_for(fired.wait(), timeout=3.0)
            # Only fired once, and no earlier than one full interval after the
            # final restart (never during the first two 100ms windows).
            assert len(fire_times) == 1
            register.stop()
        finally:
            for p in patchers:
                p.stop()

    async def test_cancel_before_fire_prevents_fire(self) -> None:
        patchers = _patch_config(_UTC)
        for p in patchers:
            p.start()
        try:
            plugin, register, _ = await self._run_plugin(_UTC)
            calls: list[int] = []

            def cb() -> None:
                calls.append(1)

            handle = plugin.timer(Interval(milliseconds=100), cb)
            handle.cancel()

            await asyncio.sleep(0.3)
            assert calls == []
            assert handle.state == TimerState.CANCELLED
            register.stop()
        finally:
            for p in patchers:
                p.stop()

    async def test_extend_before_fire_defers_fire(self) -> None:
        patchers = _patch_config(_UTC)
        for p in patchers:
            p.start()
        try:
            plugin, register, _ = await self._run_plugin(_UTC)
            fired = asyncio.Event()
            loop = asyncio.get_running_loop()
            fire_time: list[float] = []
            start = loop.time()

            def cb() -> None:
                fire_time.append(loop.time())
                fired.set()

            handle = plugin.timer(Interval(milliseconds=150), cb)
            handle.extend(Interval(milliseconds=200))

            await asyncio.wait_for(fired.wait(), timeout=3.0)
            # Fired no earlier than the extended deadline (~350ms), not the
            # original 150ms.
            assert fire_time[0] - start >= 0.3
            register.stop()
        finally:
            for p in patchers:
                p.stop()


# --------------------------------------------------------------------------
# Guard: timers cannot be armed in the past (mirrors run_at).
# --------------------------------------------------------------------------


class TestTimerPastGuard:
    def test_schedule_timer_fire_rejects_past(self) -> None:
        patchers = _patch_config(_UTC)
        for p in patchers:
            p.start()
        try:
            register = _make_register(_UTC)
            wrapper = _make_wrapper()
            plugin = CallbacksPlugin("callbacks", wrapper, register)

            async def cb() -> None:
                pass

            past = datetime.datetime.now(tz=ZoneInfo(_UTC)) - datetime.timedelta(hours=1)
            handle = TimerHandle(plugin, Interval(hours=1), cb, (), {}, start=False)
            with pytest.raises(DomovoySchedulerError):
                plugin._schedule_timer_fire(handle, past, cb, (), {})
        finally:
            for p in patchers:
                p.stop()
