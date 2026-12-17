"""Watchdog — auto-restart FAILED apps with backoff.

Coverage (unit level, WatchdogSupervisor with a fake clock — no real waits):

- Failure -> backoff restart -> success resets backoff.
- Max attempts -> give up, leave FAILED, notify once.
- Per-app opt-out never arms.
- Disabled watchdog is an inert no-op.
- Manual restart resets/cancels a pending retry.
- Reload event resets touched apps and re-arms failed apps cleanly (no double count).
- The watchdog's own restart failure does not re-enter as a fresh failure
  (restart_in_progress guard).
- Stability window: a flap back to FAILED during the window continues backoff.
- History records + JSON-serializability.

The engine-level integration (FAILED hook, reload interplay, notify wiring) is
tested in test_watchdog_engine.py.
"""

from __future__ import annotations

import asyncio
import datetime

import pytest

from domovoy.core.watchdog import (
    WatchdogOutcome,
    WatchdogSupervisor,
)


# ---------------------------------------------------------------------------
# Fake clock: a controllable sleep that lets the test advance backoff instantly.
# ---------------------------------------------------------------------------


class FakeClock:
    """Deterministic sleep replacement.

    ``sleep`` records the requested delay and returns immediately (after
    yielding to the loop once so scheduled tasks make progress). ``now``
    advances by each slept amount so timestamps in records move forward.
    """

    def __init__(self) -> None:
        self.sleeps: list[float] = []
        self._now = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self._now += datetime.timedelta(seconds=seconds)
        # Yield so pending tasks run in a predictable order.
        await asyncio.sleep(0)

    def now(self) -> datetime.datetime:
        return self._now


class RestartRecorder:
    """Stand-in for engine.restart_app that returns a scripted sequence of results."""

    def __init__(self, results: list[bool]) -> None:
        # Each entry: True == restart reached RUNNING, False == still FAILED.
        self._results = list(results)
        self.calls: list[str] = []
        self.running: dict[str, bool] = {}

    async def restart_app(self, app_name: str):  # noqa: ANN201
        from domovoy.core.app_infra import AppActionResult  # noqa: PLC0415

        self.calls.append(app_name)
        success = self._results.pop(0) if self._results else False
        self.running[app_name] = success
        return AppActionResult(success=success, message="ok" if success else "still failed")


def _make_supervisor(
    *,
    clock: FakeClock,
    recorder: RestartRecorder,
    enabled: bool = True,
    max_retries: int = 3,
    backoff_schedule: tuple[float, ...] = (30.0, 120.0, 600.0),
    stability_window_seconds: float = 0.0,
    opted_out=None,
    notify=None,
) -> tuple[WatchdogSupervisor, list[tuple[str, str | None]]]:
    notifications: list[tuple[str, str | None]] = []

    async def _notify(app_name: str, error: str | None) -> None:
        notifications.append((app_name, error))

    supervisor = WatchdogSupervisor(
        enabled=enabled,
        max_retries=max_retries,
        backoff_schedule=backoff_schedule,
        stability_window_seconds=stability_window_seconds,
        history_size=50,
        restart_app=recorder.restart_app,
        is_app_running=lambda name: recorder.running.get(name, False),
        notify_exhausted=notify or _notify,
        opted_out=opted_out,
        sleep=clock.sleep,
        now=clock.now,
    )
    return supervisor, notifications


async def _drain() -> None:
    """Let all currently-scheduled watchdog tasks run to completion."""
    for _ in range(50):
        await asyncio.sleep(0)


def _state(sup: WatchdogSupervisor, app_name: str):  # noqa: ANN202
    """Return the app's watchdog state, asserting it exists (typed non-None)."""
    state = sup.get_state(app_name)
    assert state is not None
    return state


# ---------------------------------------------------------------------------
# Backoff schedule math
# ---------------------------------------------------------------------------


def test_backoff_schedule_and_cap() -> None:
    clock = FakeClock()
    recorder = RestartRecorder([])
    sup, _ = _make_supervisor(clock=clock, recorder=recorder, backoff_schedule=(30.0, 120.0, 600.0))
    assert sup.backoff_for_attempt(0) == 30.0
    assert sup.backoff_for_attempt(1) == 120.0
    assert sup.backoff_for_attempt(2) == 600.0
    # Past the end, the last value repeats (the cap).
    assert sup.backoff_for_attempt(3) == 600.0
    assert sup.backoff_for_attempt(99) == 600.0


# ---------------------------------------------------------------------------
# Success path: failure -> backoff restart -> success resets backoff
# ---------------------------------------------------------------------------


async def test_failure_then_successful_restart_resets_backoff() -> None:
    clock = FakeClock()
    recorder = RestartRecorder([True])  # first restart succeeds
    sup, notifications = _make_supervisor(clock=clock, recorder=recorder)

    sup.on_app_failed("app")
    await _drain()

    assert recorder.calls == ["app"]
    assert clock.sleeps[0] == 30.0  # first backoff before the restart
    # Recovery resets state.
    state = sup.get_state("app")
    assert state is not None
    assert state.attempts == 0
    assert state.given_up is False
    assert notifications == []  # no give-up notification on recovery

    history = sup.get_history()
    assert history[0].outcome == WatchdogOutcome.RECOVERED
    assert history[0].app_name == "app"


async def test_multiple_failures_before_success() -> None:
    clock = FakeClock()
    # First two restarts fail, third succeeds.
    recorder = RestartRecorder([False, False, True])
    sup, notifications = _make_supervisor(clock=clock, recorder=recorder, max_retries=5)

    sup.on_app_failed("app")
    await _drain()

    assert recorder.calls == ["app", "app", "app"]
    # Backoffs used: 30 (attempt1), 120 (attempt2), 600 (attempt3).
    assert clock.sleeps[:3] == [30.0, 120.0, 600.0]
    assert notifications == []
    assert _state(sup, "app").attempts == 0  # reset on eventual success


# ---------------------------------------------------------------------------
# Give-up path: max attempts exhausted -> leave FAILED + notify once
# ---------------------------------------------------------------------------


async def test_exhausted_retries_gives_up_and_notifies_once() -> None:
    clock = FakeClock()
    recorder = RestartRecorder([False, False])  # never recovers
    sup, notifications = _make_supervisor(clock=clock, recorder=recorder, max_retries=2)

    sup.on_app_failed("app")
    await _drain()

    assert recorder.calls == ["app", "app"]  # exactly max_retries attempts
    assert len(notifications) == 1
    assert notifications[0][0] == "app"

    assert _state(sup, "app").given_up is True

    outcomes = [r.outcome for r in sup.get_history()]
    assert WatchdogOutcome.EXHAUSTED in outcomes

    # A further failure while given-up does not re-arm (waits for manual/reload).
    sup.on_app_failed("app")
    await _drain()
    assert recorder.calls == ["app", "app"]  # unchanged


# ---------------------------------------------------------------------------
# Per-app opt-out
# ---------------------------------------------------------------------------


async def test_opted_out_app_never_arms() -> None:
    clock = FakeClock()
    recorder = RestartRecorder([True])
    sup, _ = _make_supervisor(
        clock=clock,
        recorder=recorder,
        opted_out=lambda name: name == "app",
    )
    sup.on_app_failed("app")
    await _drain()
    assert recorder.calls == []
    assert sup.get_state("app") is None


# ---------------------------------------------------------------------------
# Disabled watchdog is inert
# ---------------------------------------------------------------------------


async def test_disabled_watchdog_is_noop() -> None:
    clock = FakeClock()
    recorder = RestartRecorder([True])
    sup, _ = _make_supervisor(clock=clock, recorder=recorder, enabled=False)
    sup.on_app_failed("app")
    sup.on_reload_event(["app"], ["app"])
    sup.on_manual_restart("app")
    await _drain()
    assert recorder.calls == []


# ---------------------------------------------------------------------------
# Manual restart resets / cancels pending retry
# ---------------------------------------------------------------------------


async def test_manual_restart_cancels_pending_retry_and_resets() -> None:
    clock = FakeClock()
    # Make the first backoff long so the retry is still pending when we intervene.
    recorder = RestartRecorder([False, True])

    notifications: list[tuple[str, str | None]] = []

    async def _notify(app_name: str, error: str | None) -> None:
        notifications.append((app_name, error))

    # A sleep that blocks forever so the scheduled retry never fires on its own.
    blocked = asyncio.Event()

    async def blocking_sleep(_seconds: float) -> None:
        await blocked.wait()

    sup = WatchdogSupervisor(
        enabled=True,
        max_retries=3,
        backoff_schedule=(30.0,),
        stability_window_seconds=0.0,
        history_size=10,
        restart_app=recorder.restart_app,
        is_app_running=lambda name: recorder.running.get(name, False),
        notify_exhausted=_notify,
        sleep=blocking_sleep,
        now=clock.now,
    )

    sup.on_app_failed("app")
    await _drain()
    # Retry is pending (sleeping); no restart fired yet.
    assert recorder.calls == []

    # Manual restart cancels the pending retry and resets state.
    sup.on_manual_restart("app")
    await _drain()
    state = sup.get_state("app")
    assert state is not None
    assert state.attempts == 0

    # Unblock: the cancelled retry must not fire.
    blocked.set()
    await _drain()
    assert recorder.calls == []


# ---------------------------------------------------------------------------
# Reload interplay: reset touched apps, re-arm failed apps cleanly
# ---------------------------------------------------------------------------


async def test_reload_event_resets_and_rearms_failed_app() -> None:
    clock = FakeClock()
    recorder = RestartRecorder([True])
    sup, notifications = _make_supervisor(clock=clock, recorder=recorder, max_retries=3)

    # Simulate a prior failure episode with 2 attempts already spent.
    state = sup._get_or_create_state("app")  # noqa: SLF001 - test reaches into state
    state.attempts = 2

    # A reload touches "app" and leaves it FAILED. Backoff must reset to attempt
    # #1 (30s), not continue from attempt #3.
    sup.on_reload_event(["app"], ["app"])
    await _drain()

    assert recorder.calls == ["app"]
    assert clock.sleeps[0] == 30.0  # fresh episode, first backoff
    assert notifications == []


async def test_reload_event_cancels_pending_retry_no_double_count() -> None:
    clock = FakeClock()
    recorder = RestartRecorder([False, True])

    blocked = asyncio.Event()

    async def blocking_sleep(_seconds: float) -> None:
        await blocked.wait()

    sup, _ = _make_supervisor(clock=clock, recorder=recorder)
    # Swap in the blocking sleep so the retry stays pending.
    sup._WatchdogSupervisor__sleep = blocking_sleep  # type: ignore[attr-defined]  # noqa: SLF001

    sup.on_app_failed("app")
    await _drain()
    assert recorder.calls == []  # pending

    # A reload that leaves the app RUNNING (empty failed list) must cancel the
    # pending retry entirely.
    sup.on_reload_event(["app"], [])
    await _drain()
    blocked.set()
    await _drain()
    assert recorder.calls == []


# ---------------------------------------------------------------------------
# Watchdog's own restart failure does not re-enter as a fresh failure
# ---------------------------------------------------------------------------


async def test_restart_in_progress_guard_ignores_self_induced_failure() -> None:
    clock = FakeClock()
    recorder = RestartRecorder([False, False])
    notifications: list[tuple[str, str | None]] = []

    async def _notify(app_name: str, error: str | None) -> None:
        notifications.append((app_name, error))

    sup: WatchdogSupervisor  # forward ref for the closure below

    # restart_app itself calls on_app_failed re-entrantly, simulating the engine's
    # FAILED hook firing during the watchdog's own restart. The guard must swallow
    # it (restart_in_progress is True) so no extra pending retry is stacked.
    async def restart_with_reentrant_failure(app_name: str):  # noqa: ANN202
        from domovoy.core.app_infra import AppActionResult  # noqa: PLC0415

        recorder.calls.append(app_name)
        # This is exactly what the engine FAILED hook does during a watchdog
        # restart; it must be a guarded no-op.
        sup.on_app_failed(app_name)
        # Also assert the pending slot was not populated by the re-entrant call.
        pending = getattr(sup, "_WatchdogSupervisor__pending")  # noqa: B009
        assert "app" not in pending
        return AppActionResult(success=False, message="still failed")

    sup = WatchdogSupervisor(
        enabled=True,
        max_retries=2,
        backoff_schedule=(30.0, 120.0),
        stability_window_seconds=0.0,
        history_size=10,
        restart_app=restart_with_reentrant_failure,
        is_app_running=lambda _name: False,
        notify_exhausted=_notify,
        sleep=clock.sleep,
        now=clock.now,
    )

    sup.on_app_failed("app")
    await _drain()

    # Exactly max_retries attempts: the re-entrant failures were swallowed, so
    # backoff progressed linearly (no stacked episodes) and gave up once.
    assert recorder.calls == ["app", "app"]
    assert len(notifications) == 1


# ---------------------------------------------------------------------------
# Stability window: flap back to FAILED during the window continues backoff
# ---------------------------------------------------------------------------


async def test_stability_window_flap_continues_backoff() -> None:
    clock = FakeClock()
    # Restart 1 "succeeds" (reaches RUNNING) but is_app_running reports False
    # after the stability window (flapped). Restart 2 truly succeeds.
    recorder = RestartRecorder([True, True])

    # Override running: after the first restart, report NOT running during the
    # stability check; after the second, report running.
    running_sequence = [False, True]

    def is_running(_name: str) -> bool:
        return running_sequence.pop(0) if running_sequence else True

    notifications: list[tuple[str, str | None]] = []

    async def _notify(app_name: str, error: str | None) -> None:
        notifications.append((app_name, error))

    sup = WatchdogSupervisor(
        enabled=True,
        max_retries=3,
        backoff_schedule=(30.0, 120.0),
        stability_window_seconds=10.0,
        history_size=10,
        restart_app=recorder.restart_app,
        is_app_running=is_running,
        notify_exhausted=_notify,
        sleep=clock.sleep,
        now=clock.now,
    )

    sup.on_app_failed("app")
    await _drain()

    assert recorder.calls == ["app", "app"]  # flap forced a second restart
    # Sleeps: backoff(30) + stability(10) + backoff(120) + stability(10).
    assert 10.0 in clock.sleeps  # stability window was applied
    assert notifications == []  # eventually recovered
    assert _state(sup, "app").attempts == 0


# ---------------------------------------------------------------------------
# Records are JSON-serializable
# ---------------------------------------------------------------------------


async def test_records_are_serializable() -> None:
    import json  # noqa: PLC0415

    clock = FakeClock()
    recorder = RestartRecorder([True])
    sup, _ = _make_supervisor(clock=clock, recorder=recorder)
    sup.on_app_failed("app")
    await _drain()

    for record in sup.get_history():
        data = record.to_dict()
        # Round-trips through json without a custom encoder.
        json.dumps(data)
        assert data["app_name"] == "app"
        assert "outcome" in data

    json.dumps(_state(sup, "app").to_dict())


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_watchdog_config_defaults_disabled() -> None:
    from domovoy.core.configuration import WatchdogConfig  # noqa: PLC0415

    cfg = WatchdogConfig()
    # Default OFF: auto-restart can mask real bugs, so it must be opted into.
    assert cfg.enabled is False
    assert cfg.max_retries == 5
    assert cfg.backoff_schedule == [30.0, 120.0, 600.0, 3600.0]
    assert cfg.stability_window_seconds == 30.0
    cfg.validate()  # defaults are valid


def test_watchdog_config_validation_rejects_bad_values() -> None:
    from domovoy.core.configuration import WatchdogConfig  # noqa: PLC0415

    with pytest.raises(ValueError, match="max_retries"):
        WatchdogConfig(max_retries=-1).validate()
    with pytest.raises(ValueError, match="backoff_schedule"):
        WatchdogConfig(backoff_schedule=[30.0, -1.0]).validate()
    with pytest.raises(ValueError, match="stability_window_seconds"):
        WatchdogConfig(stability_window_seconds=-1.0).validate()
    with pytest.raises(ValueError, match="history_size"):
        WatchdogConfig(history_size=0).validate()


async def test_stop_cancels_pending_retries() -> None:
    clock = FakeClock()
    recorder = RestartRecorder([False])

    blocked = asyncio.Event()

    async def blocking_sleep(_seconds: float) -> None:
        await blocked.wait()

    sup, _ = _make_supervisor(clock=clock, recorder=recorder)
    sup._WatchdogSupervisor__sleep = blocking_sleep  # type: ignore[attr-defined]  # noqa: SLF001

    sup.on_app_failed("app")
    await _drain()
    await sup.stop()
    blocked.set()
    await _drain()
    assert recorder.calls == []
