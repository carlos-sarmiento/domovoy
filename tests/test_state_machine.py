"""Tests for state machine helper.

Covers:
- Basic transition validation (valid and invalid).
- Entry/exit hook invocation and ordering.
- Self-transition rejection.
- Per-state timed auto-transition via the fake-clock timer seam.
- Concurrent transition serialisation (asyncio.Lock).
- Cleanup on app termination (timers cancelled via callbacks plugin).
- Optional ServEnt sensor mirroring (mock sensor).
- StateMachine accessible through both ``callbacks.state_machine()`` and
  ``utils.state_machine()``.
"""

from __future__ import annotations

import asyncio
import datetime
from enum import Enum, auto
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.errors import DomovoyStateMachineError
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.plugins.callbacks import CallbacksPlugin
from domovoy.plugins.callbacks.state_machine import StateMachine
from domovoy.plugins.callbacks.timer_handle import TimerHandle

_UTC = "UTC"


# --------------------------------------------------------------------------
# Shared test helpers (mirrors test_timer_handle.py fixture style)
# --------------------------------------------------------------------------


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


class _FakeClock:
    """A controllable clock the plugin reads through its ``_now`` seam."""

    def __init__(self, start: datetime.datetime) -> None:
        self.now = start

    def advance(self, delta: datetime.timedelta) -> None:
        self.now += delta


class _StubbedEnv:
    """A real CallbacksPlugin whose scheduler side-effects are intercepted.

    ``fire(callback_id)`` drives the timer handle's firing path without
    APScheduler.
    """

    def __init__(self, clock: _FakeClock) -> None:
        self._clock = clock
        self.wrapper = _make_wrapper()
        register = _make_register(_UTC)
        self.plugin = CallbacksPlugin("callbacks", self.wrapper, register)
        self.jobs: dict[str, tuple[TimerHandle, Any]] = {}
        self._callbacks: dict[str, Any] = {}
        self._counter = 0

        self.plugin._now = lambda: self._clock.now  # type: ignore[method-assign]

        def fake_schedule(handle, fires_at, _cb, _args, _kwargs):  # noqa: ANN001, ANN202
            self._counter += 1
            cid = f"scheduler-fake-{self._counter}"
            self.jobs[cid] = (handle, _cb)
            self.wrapper.scheduler_callbacks[cid] = MagicMock(id=cid)
            return cid

        def fake_cancel(cid):  # noqa: ANN001, ANN202
            self.jobs.pop(cid, None)
            self.wrapper.scheduler_callbacks.pop(cid, None)

        self.plugin._schedule_timer_fire = fake_schedule  # type: ignore[method-assign]
        self.plugin._cancel_timer_job = fake_cancel  # type: ignore[method-assign]

    async def fire(self, callback_id: str) -> None:
        """Fire the timer identified by *callback_id*, invoking its callback."""
        handle, _cb = self.jobs.pop(callback_id)
        self.wrapper.scheduler_callbacks.pop(callback_id, None)
        handle._on_fire(callback_id)  # noqa: SLF001
        # Invoke the wrapped user callback (the one the StateMachine registered).
        if _cb is not None:
            result = _cb()
            if asyncio.iscoroutine(result):
                await result


@pytest.fixture
def env():
    patchers = _patch_config(_UTC)
    for p in patchers:
        p.start()
    clock = _FakeClock(datetime.datetime(2024, 1, 1, 12, 0, 0, tzinfo=ZoneInfo(_UTC)))
    try:
        yield _StubbedEnv(clock), clock
    finally:
        for p in patchers:
            p.stop()


# --------------------------------------------------------------------------
# State enum used across tests
# --------------------------------------------------------------------------


class S(Enum):
    IDLE = auto()
    RUNNING = auto()
    ERROR = auto()
    DONE = auto()


_TRANSITIONS: dict[S, list[S]] = {
    S.IDLE: [S.RUNNING, S.ERROR],
    S.RUNNING: [S.IDLE, S.ERROR, S.DONE],
    S.ERROR: [S.IDLE],
    # S.DONE is a terminal sink — absent from the dict
}


def _make_machine(
    plugin: CallbacksPlugin,
    *,
    initial: S = S.IDLE,
    transitions: dict[S, list[S]] | None = None,
    mirror_sensor: object | None = None,
) -> StateMachine[S]:
    return StateMachine(
        plugin,
        S,
        initial,
        transitions if transitions is not None else _TRANSITIONS,
        mirror_sensor=mirror_sensor,  # type: ignore[arg-type]
    )


# --------------------------------------------------------------------------
# Tests: initial state
# --------------------------------------------------------------------------


class TestInitialState:
    def test_initial_state_is_accessible(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)
        assert m.state is S.IDLE
        assert m.current is S.IDLE

    def test_state_and_current_are_aliases(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin, initial=S.RUNNING)
        assert m.state is m.current is S.RUNNING


# --------------------------------------------------------------------------
# Tests: valid transitions
# --------------------------------------------------------------------------


class TestValidTransitions:
    @pytest.mark.asyncio
    async def test_simple_transition_updates_state(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)
        await m.transition_to(S.RUNNING)
        assert m.state is S.RUNNING

    @pytest.mark.asyncio
    async def test_chain_of_transitions(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)
        await m.transition_to(S.RUNNING)
        await m.transition_to(S.DONE)
        assert m.state is S.DONE


# --------------------------------------------------------------------------
# Tests: invalid transitions
# --------------------------------------------------------------------------


class TestInvalidTransitions:
    @pytest.mark.asyncio
    async def test_invalid_target_raises(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)  # IDLE -> DONE is not allowed
        with pytest.raises(DomovoyStateMachineError, match="Invalid transition"):
            await m.transition_to(S.DONE)
        # State is unchanged after a rejected transition.
        assert m.state is S.IDLE

    @pytest.mark.asyncio
    async def test_self_transition_raises(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)
        with pytest.raises(DomovoyStateMachineError, match="Self-transition"):
            await m.transition_to(S.IDLE)

    @pytest.mark.asyncio
    async def test_terminal_sink_raises(self, env) -> None:
        """DONE is not in the transitions map — cannot leave it."""
        e, _ = env
        m = _make_machine(e.plugin, initial=S.DONE)
        with pytest.raises(DomovoyStateMachineError, match="No transitions are declared"):
            await m.transition_to(S.IDLE)

    @pytest.mark.asyncio
    async def test_error_message_lists_allowed_targets(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)  # IDLE allows [RUNNING, ERROR]
        with pytest.raises(DomovoyStateMachineError, match=r"S\.RUNNING.*S\.ERROR|S\.ERROR.*S\.RUNNING"):
            await m.transition_to(S.DONE)


# --------------------------------------------------------------------------
# Tests: entry / exit hooks and ordering
# --------------------------------------------------------------------------


class TestHooks:
    @pytest.mark.asyncio
    async def test_on_enter_hook_is_called(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)
        called: list[str] = []
        m.on_enter(S.RUNNING, lambda: called.append("enter"))
        await m.transition_to(S.RUNNING)
        assert called == ["enter"]

    @pytest.mark.asyncio
    async def test_on_exit_hook_is_called(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)
        called: list[str] = []
        m.on_exit(S.IDLE, lambda: called.append("exit"))
        await m.transition_to(S.RUNNING)
        assert called == ["exit"]

    @pytest.mark.asyncio
    async def test_exit_before_enter(self, env) -> None:
        """Exit hook for old state must run before entry hook for new state."""
        e, _ = env
        m = _make_machine(e.plugin)
        order: list[str] = []
        m.on_exit(S.IDLE, lambda: order.append("exit_idle"))
        m.on_enter(S.RUNNING, lambda: order.append("enter_running"))
        await m.transition_to(S.RUNNING)
        assert order == ["exit_idle", "enter_running"]

    @pytest.mark.asyncio
    async def test_multiple_enter_hooks_called_in_order(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)
        order: list[int] = []
        m.on_enter(S.RUNNING, lambda: order.append(1))
        m.on_enter(S.RUNNING, lambda: order.append(2))
        m.on_enter(S.RUNNING, lambda: order.append(3))
        await m.transition_to(S.RUNNING)
        assert order == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_async_hooks_are_awaited(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)
        called: list[str] = []

        async def async_hook() -> None:
            called.append("async")

        m.on_enter(S.RUNNING, async_hook)
        await m.transition_to(S.RUNNING)
        assert called == ["async"]

    @pytest.mark.asyncio
    async def test_hooks_not_fired_for_invalid_transition(self, env) -> None:
        """Neither exit nor entry hooks should fire if the transition is invalid."""
        e, _ = env
        m = _make_machine(e.plugin)
        called: list[str] = []
        m.on_exit(S.IDLE, lambda: called.append("exit"))
        m.on_enter(S.DONE, lambda: called.append("enter"))

        with pytest.raises(DomovoyStateMachineError):
            await m.transition_to(S.DONE)

        assert called == []

    @pytest.mark.asyncio
    async def test_state_is_updated_before_entry_hook(self, env) -> None:
        """The machine's ``state`` property must reflect the new state inside an entry hook."""
        e, _ = env
        m = _make_machine(e.plugin)
        state_inside_hook: list[S] = []

        def hook() -> None:
            state_inside_hook.append(m.state)

        m.on_enter(S.RUNNING, hook)
        await m.transition_to(S.RUNNING)
        assert state_inside_hook == [S.RUNNING]

    @pytest.mark.asyncio
    async def test_state_is_old_inside_exit_hook(self, env) -> None:
        """The machine's ``state`` still reflects the old state inside an exit hook."""
        e, _ = env
        m = _make_machine(e.plugin)
        state_inside_hook: list[S] = []

        def hook() -> None:
            state_inside_hook.append(m.state)

        m.on_exit(S.IDLE, hook)
        await m.transition_to(S.RUNNING)
        assert state_inside_hook == [S.IDLE]


# --------------------------------------------------------------------------
# Tests: timed auto-transition via fake-clock seam
# --------------------------------------------------------------------------


class TestTimedAutoTransition:
    @pytest.mark.asyncio
    async def test_timeout_arms_timer_on_enter(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)
        m.after(S.RUNNING, Interval(minutes=5), goto=S.IDLE)
        assert not e.jobs  # no timer before transition
        await m.transition_to(S.RUNNING)
        assert len(e.jobs) == 1  # timer armed on entry

    @pytest.mark.asyncio
    async def test_timeout_cancelled_on_exit(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)
        m.after(S.RUNNING, Interval(minutes=5), goto=S.IDLE)
        await m.transition_to(S.RUNNING)
        assert len(e.jobs) == 1
        await m.transition_to(S.IDLE)
        assert not e.jobs  # timer cancelled on exit

    @pytest.mark.asyncio
    async def test_timeout_fires_auto_transition(self, env) -> None:
        """When the timeout fires, the machine auto-transitions to the goto state."""
        e, clock = env
        m = _make_machine(e.plugin)
        m.after(S.RUNNING, Interval(minutes=5), goto=S.IDLE)
        await m.transition_to(S.RUNNING)

        # There should be exactly one pending timer.
        assert len(e.jobs) == 1
        cid = next(iter(e.jobs))

        # Advance the clock past the timeout and fire the job.
        clock.advance(datetime.timedelta(minutes=5))
        await e.fire(cid)

        assert m.state is S.IDLE

    @pytest.mark.asyncio
    async def test_explicit_transition_cancels_pending_timeout(self, env) -> None:
        """An explicit transition before the timeout fires should cancel the timer."""
        e, _ = env
        m = _make_machine(e.plugin)
        m.after(S.RUNNING, Interval(minutes=5), goto=S.IDLE)
        await m.transition_to(S.RUNNING)
        cid = next(iter(e.jobs))

        # Manually transition before the timeout fires.
        await m.transition_to(S.IDLE)
        assert cid not in e.jobs  # timer was cancelled
        assert m.state is S.IDLE

    @pytest.mark.asyncio
    async def test_stale_timer_fire_is_ignored(self, env) -> None:
        """If a timer fires after the machine left the guarded state, it is a no-op."""
        e, _ = env
        m = _make_machine(e.plugin)
        m.after(S.RUNNING, Interval(minutes=5), goto=S.IDLE)
        await m.transition_to(S.RUNNING)

        # Race: machine leaves before the timer fires.
        # We fake the scenario by NOT going through the proper cancel path;
        # instead, we manually remove the timer from jobs (as if it slipped by).
        old_cid = next(iter(e.jobs))
        handle, cb = e.jobs.pop(old_cid)
        e.wrapper.scheduler_callbacks.pop(old_cid, None)
        # Corrupt the timeout: pretend we're back in IDLE already.
        await m.transition_to(S.IDLE)

        # Now fire the old timer's callback directly. It should be a no-op.
        # The StateMachine guard ``if self._current is not captured_state`` catches this.
        if cb is not None:
            result = cb()
            if asyncio.iscoroutine(result):
                await result  # Must not raise or change state.

        assert m.state is S.IDLE

    @pytest.mark.asyncio
    async def test_no_timeout_configured_does_not_arm_timer(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)
        # No .after() calls.
        await m.transition_to(S.RUNNING)
        assert not e.jobs

    @pytest.mark.asyncio
    async def test_string_interval_accepted(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)
        m.after(S.RUNNING, "5m", goto=S.IDLE)
        await m.transition_to(S.RUNNING)
        assert len(e.jobs) == 1

    @pytest.mark.asyncio
    async def test_timedelta_interval_accepted(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin)
        m.after(S.RUNNING, datetime.timedelta(minutes=5), goto=S.IDLE)
        await m.transition_to(S.RUNNING)
        assert len(e.jobs) == 1


# --------------------------------------------------------------------------
# Tests: concurrent transition serialisation
# --------------------------------------------------------------------------


class TestConcurrentTransitions:
    @pytest.mark.asyncio
    async def test_concurrent_transitions_are_serialised(self, env) -> None:
        """Two concurrent transition_to() calls must not interleave hook execution."""
        e, _ = env
        m = _make_machine(e.plugin)
        order: list[str] = []

        async def slow_enter() -> None:
            order.append("enter_start")
            await asyncio.sleep(0)  # yield — should NOT let a second transition sneak in
            order.append("enter_end")

        m.on_enter(S.RUNNING, slow_enter)

        # Launch two concurrent transitions; both are valid (IDLE -> RUNNING, RUNNING -> IDLE)
        # but the first must complete before the second starts.
        t1 = asyncio.create_task(m.transition_to(S.RUNNING))
        t2 = asyncio.create_task(m.transition_to(S.RUNNING))  # will fail: becomes self-transition after t1

        results = await asyncio.gather(t1, t2, return_exceptions=True)

        # t1 should succeed.
        assert results[0] is None  # no exception
        # t2 should fail because after t1 completes the machine is in RUNNING
        # and RUNNING -> RUNNING is a self-transition.
        assert isinstance(results[1], DomovoyStateMachineError)

        # The hook should have completed without interleaving.
        assert order == ["enter_start", "enter_end"]


# --------------------------------------------------------------------------
# Tests: ServEnt mirror sensor
# --------------------------------------------------------------------------


class TestMirrorSensor:
    @pytest.mark.asyncio
    async def test_mirror_sensor_updated_on_transition(self, env) -> None:
        e, _ = env
        mock_sensor = AsyncMock()
        m = _make_machine(e.plugin, mirror_sensor=mock_sensor)
        await m.transition_to(S.RUNNING)
        mock_sensor.set_to.assert_called_once_with("running")

    @pytest.mark.asyncio
    async def test_mirror_sensor_uses_lower_case_name(self, env) -> None:
        e, _ = env
        mock_sensor = AsyncMock()
        m = _make_machine(e.plugin, mirror_sensor=mock_sensor)
        await m.transition_to(S.ERROR)
        mock_sensor.set_to.assert_called_once_with("error")

    @pytest.mark.asyncio
    async def test_no_mirror_sensor_does_not_crash(self, env) -> None:
        e, _ = env
        m = _make_machine(e.plugin, mirror_sensor=None)
        await m.transition_to(S.RUNNING)  # must not raise
        assert m.state is S.RUNNING

    @pytest.mark.asyncio
    async def test_mirror_not_called_on_invalid_transition(self, env) -> None:
        e, _ = env
        mock_sensor = AsyncMock()
        m = _make_machine(e.plugin, mirror_sensor=mock_sensor)
        with pytest.raises(DomovoyStateMachineError):
            await m.transition_to(S.DONE)
        mock_sensor.set_to.assert_not_called()


# --------------------------------------------------------------------------
# Tests: cleanup on termination (timers are wrapper-owned)
# --------------------------------------------------------------------------


class TestCleanupOnTermination:
    @pytest.mark.asyncio
    async def test_pending_timeout_cancelled_when_wrapper_clears(self, env) -> None:
        """The timer handle cancels the scheduler job via _cancel_timer_job.

        When the machine transitions out of a state, _cancel_timeout() is called
        and the timer handle calls _cancel_timer_job(), which routes through the
        stubbed fake_cancel in _StubbedEnv.  After a second transition the job
        is removed from e.jobs.
        """
        e, _ = env
        m = _make_machine(e.plugin)
        m.after(S.RUNNING, Interval(minutes=10), goto=S.IDLE)
        await m.transition_to(S.RUNNING)
        assert len(e.jobs) == 1
        cid = next(iter(e.jobs))

        # Transition away from RUNNING — this triggers _cancel_timeout() which
        # calls handle.cancel() → _cancel_timer_job() → fake_cancel().
        await m.transition_to(S.IDLE)

        assert cid not in e.jobs
        assert cid not in e.wrapper.scheduler_callbacks

    @pytest.mark.asyncio
    async def test_timer_handle_reference_cleared_on_exit(self, env) -> None:
        """After leaving a state with a timeout, _timeout_timer is set to None."""
        e, _ = env
        m = _make_machine(e.plugin)
        m.after(S.RUNNING, Interval(minutes=10), goto=S.IDLE)
        await m.transition_to(S.RUNNING)
        assert m._timeout_timer is not None  # noqa: SLF001
        await m.transition_to(S.IDLE)
        assert m._timeout_timer is None  # noqa: SLF001


# --------------------------------------------------------------------------
# Tests: callbacks.state_machine() factory
# --------------------------------------------------------------------------


class TestCallbacksFactory:
    @pytest.mark.asyncio
    async def test_factory_returns_state_machine(self, env) -> None:
        e, _ = env
        with patch("domovoy.plugins.callbacks.CallbacksPlugin.state_machine", wraps=e.plugin.state_machine):
            m = await e.plugin.state_machine(S, initial=S.IDLE, transitions=_TRANSITIONS)
        assert isinstance(m, StateMachine)
        assert m.state is S.IDLE

    @pytest.mark.asyncio
    async def test_factory_no_mirror_servent_when_none(self, env) -> None:
        e, _ = env
        m = await e.plugin.state_machine(S, initial=S.IDLE, transitions=_TRANSITIONS, mirror_to_servent=None)
        assert m._mirror_sensor is None  # noqa: SLF001

    @pytest.mark.asyncio
    async def test_factory_mirror_servent_creates_sensor_when_servents_available(self, env) -> None:
        e, _ = env
        mock_servents = AsyncMock()
        mock_sensor = AsyncMock()
        mock_servents.create_sensor = AsyncMock(return_value=mock_sensor)

        # Register the mock servents plugin on the wrapper.
        from domovoy.plugins.servents import ServentsPlugin  # noqa: PLC0415

        e.wrapper.plugins[ServentsPlugin] = {"servents": mock_servents}

        m = await e.plugin.state_machine(
            S,
            initial=S.IDLE,
            transitions=_TRANSITIONS,
            mirror_to_servent="system_state",
        )
        mock_servents.create_sensor.assert_called_once()
        assert m._mirror_sensor is mock_sensor  # noqa: SLF001

    @pytest.mark.asyncio
    async def test_factory_no_sensor_when_servents_unavailable(self, env) -> None:
        """When no ServentsPlugin is registered (e.g. HA optional mode), mirroring is silently skipped."""
        e, _ = env
        # No servents plugin in wrapper.plugins (default state).
        m = await e.plugin.state_machine(
            S,
            initial=S.IDLE,
            transitions=_TRANSITIONS,
            mirror_to_servent="system_state",
        )
        assert m._mirror_sensor is None  # noqa: SLF001


# --------------------------------------------------------------------------
# Tests: utils.state_machine() alias
# --------------------------------------------------------------------------


class TestUtilsAlias:
    @pytest.mark.asyncio
    async def test_utils_alias_returns_state_machine(self, env) -> None:
        e, _ = env
        # Build a UtilsPlugin whose wrapper can reach the callbacks plugin.
        from domovoy.plugins.utils import UtilsPlugin  # noqa: PLC0415

        wrapper = e.wrapper
        # Register the callbacks plugin on the wrapper so get_pluginx can find it.
        from domovoy.plugins.callbacks import CallbacksPlugin  # noqa: PLC0415

        wrapper.plugins[CallbacksPlugin] = {"callbacks": e.plugin}

        utils = UtilsPlugin("utils", wrapper)
        m = await utils.state_machine(S, initial=S.IDLE, transitions=_TRANSITIONS)
        assert isinstance(m, StateMachine)
        assert m.state is S.IDLE
