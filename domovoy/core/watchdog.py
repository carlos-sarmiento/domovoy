"""Watchdog — auto-restart FAILED apps with exponential backoff.

When an app enters FAILED status the engine hands it to this supervisor, which
schedules retries on a configurable backoff schedule (e.g. 30s -> 2m -> 10m ->
1h) up to a max-attempts cap. Many real failures are transient (a cloud API
timing out during ``initialize()``, an HA race at boot, a flaky device), and
the watchdog is what turns those from "dead until I notice" into "recovered on
its own".

Design notes for dependent features and reviewers:

- **Config-gated, default OFF.** Auto-restart can mask a real bug (an app that
  fails every time will just churn), so it is opt-in. When disabled the engine
  never constructs live state for it and the hooks are cheap no-ops.

- **Reload interplay is the hard part.** A hot reload TERMINATES and restarts
  apps through the ``DependencyTracker`` pipeline. The watchdog must not fight
  that pipeline. Two rules keep them from colliding:

  1. Whenever a reload event touches an app (``on_reload_event``), any pending
     watchdog retry for that app is cancelled and its backoff state is reset.
     The reload is fresh user intent / new code; the watchdog defers to it. If
     the reload leaves the app FAILED, the engine's normal FAILED hook re-arms
     the watchdog from a clean slate — the reload failure counts as the trigger,
     not a double.
  2. While the watchdog is performing its OWN restart of an app, it sets a
     per-app "restart in progress" guard. The engine's FAILED hook checks this
     guard and ignores the failure the watchdog itself just produced, so a
     failed watchdog restart does not re-enter as an independent new failure.
     The watchdog's own retry loop inspects the restart result and schedules the
     next backoff itself.

- **Manual restart wins.** A manual restart (MCP ``restart_app`` / GraphQL
  ``restartApp`` / ``meta.restart_app()``) means the user intervened, so
  ``on_manual_restart`` cancels any pending retry and resets backoff. The next
  failure starts the schedule over.

- **Backoff resets on stable RUNNING.** "Success" is not just reaching RUNNING
  once — a crash-loop can flap RUNNING briefly. After a successful restart the
  watchdog waits a ``stability_window`` and, if the app is still RUNNING, resets
  its backoff state. This prevents an app that recovers for two seconds and dies
  again from silently draining its retry budget.

- **Give-up notifies via failure notifications.** When retries are exhausted the app is
  left FAILED and the failure notifier is invoked with phase ``watchdog`` so the
  user is paged exactly once, at the point where automatic recovery gave up.

- **Records are JSON-serializable.** ``WatchdogState`` and
  ``WatchdogRestartRecord`` are plain frozen/serializable dataclasses so
  history persistence (SQLite) can store them without a schema translation
  layer, and the health device and dashboard can render them.
"""

from __future__ import annotations

import asyncio
import datetime
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from domovoy.core.logging import get_logger
from domovoy.core.services.history import get_history_persistence
from domovoy.core.task_utils import run_and_forget_task

if TYPE_CHECKING:
    from domovoy.core.app_infra import AppActionResult

_log = get_logger(__name__)

# Default backoff schedule (seconds) when config leaves it unset. Matches the
# audit sketch: 30s -> 2m -> 10m -> 1h, then the last value repeats (cap).
DEFAULT_BACKOFF_SCHEDULE: tuple[float, ...] = (30.0, 120.0, 600.0, 3600.0)


class WatchdogOutcome(StrEnum):
    """Outcome of a single watchdog restart attempt."""

    RECOVERED = "recovered"
    RETRY_SCHEDULED = "retry_scheduled"
    EXHAUSTED = "exhausted"


@dataclass(frozen=True, kw_only=True)
class WatchdogRestartRecord:
    """One recorded watchdog restart attempt. Serializable."""

    app_name: str
    timestamp: datetime.datetime
    # 1-based attempt number within the current failure episode.
    attempt: int
    max_attempts: int
    # Backoff (seconds) that was waited before this attempt.
    backoff_seconds: float
    outcome: WatchdogOutcome
    error_summary: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["timestamp"] = self.timestamp.isoformat()
        data["outcome"] = str(self.outcome)
        return data


@dataclass
class WatchdogState:
    """Per-app watchdog backoff state (in-memory; JSON-serializable via to_dict).

    ``attempts`` counts restart attempts already made in the CURRENT failure
    episode. It resets to 0 on a stable RUNNING, a manual restart, or a reload
    touching the app.
    """

    app_name: str
    attempts: int = 0
    # Set while the watchdog is performing its own restart of this app, so the
    # engine FAILED hook ignores the failure the watchdog itself produced.
    restart_in_progress: bool = False
    # True once retries are exhausted; suppresses re-arming until a manual
    # restart / reload / stable RUNNING clears it.
    given_up: bool = False
    last_failure_at: datetime.datetime | None = None
    last_restart_at: datetime.datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_name": self.app_name,
            "attempts": self.attempts,
            "restart_in_progress": self.restart_in_progress,
            "given_up": self.given_up,
            "last_failure_at": self.last_failure_at.isoformat() if self.last_failure_at else None,
            "last_restart_at": self.last_restart_at.isoformat() if self.last_restart_at else None,
        }


# Injectable clock/sleep so tests drive backoff with a fake clock (no real waits).
SleepFn = Callable[[float], Awaitable[None]]
NowFn = Callable[[], datetime.datetime]


def _default_now() -> datetime.datetime:
    return datetime.datetime.now(tz=datetime.UTC)


class WatchdogSupervisor:
    """Engine-level supervisor that auto-restarts FAILED apps with backoff.

    Owned by ``AppEngine`` and wired to three engine primitives:

    - ``restart_app(app_name) -> AppActionResult`` to perform the restart
      (routes through the engine's per-app lock; the watchdog never bypasses it).
    - ``is_app_running(app_name) -> bool`` to check the stability window.
    - ``notify_exhausted(app_name, error_summary)`` to page via failure notifications.
    """

    def __init__(
        self,
        *,
        enabled: bool,
        max_retries: int,
        backoff_schedule: tuple[float, ...],
        stability_window_seconds: float,
        history_size: int,
        restart_app: Callable[[str], Awaitable[AppActionResult]],
        is_app_running: Callable[[str], bool],
        notify_exhausted: Callable[[str, str | None], Coroutine[Any, Any, None]],
        opted_out: Callable[[str], bool] | None = None,
        sleep: SleepFn | None = None,
        now: NowFn | None = None,
    ) -> None:
        self.enabled = enabled
        self.max_retries = max(0, max_retries)
        self.backoff_schedule = backoff_schedule or DEFAULT_BACKOFF_SCHEDULE
        self.stability_window_seconds = max(0.0, stability_window_seconds)
        self.__restart_app = restart_app
        self.__is_app_running = is_app_running
        self.__notify_exhausted = notify_exhausted
        self.__opted_out = opted_out or (lambda _name: False)
        self.__sleep: SleepFn = sleep or asyncio.sleep
        self.__now: NowFn = now or _default_now
        self.__states: dict[str, WatchdogState] = {}
        # Pending retry tasks keyed by app name so a reload / manual restart can
        # cancel a scheduled retry before it fires.
        self.__pending: dict[str, asyncio.Task[Any]] = {}
        self.__history: deque[WatchdogRestartRecord] = deque(maxlen=max(1, history_size))

    # ------------------------------------------------------------------
    # State access (for health/GraphQL/MCP surfaces and tests)
    # ------------------------------------------------------------------

    def get_state(self, app_name: str) -> WatchdogState | None:
        return self.__states.get(app_name)

    def get_history(self, limit: int | None = None) -> list[WatchdogRestartRecord]:
        ordered = list(reversed(self.__history))
        if limit is not None and limit >= 0:
            return ordered[:limit]
        return ordered

    def backoff_for_attempt(self, attempt_index: int) -> float:
        """Backoff seconds before the (0-based) attempt.

        The schedule value at the attempt index; past the end, the last value
        repeats (the cap).
        """
        if attempt_index < 0:
            return 0.0
        schedule = self.backoff_schedule
        if attempt_index >= len(schedule):
            return schedule[-1]
        return schedule[attempt_index]

    def _get_or_create_state(self, app_name: str) -> WatchdogState:
        state = self.__states.get(app_name)
        if state is None:
            state = WatchdogState(app_name=app_name)
            self.__states[app_name] = state
        return state

    # ------------------------------------------------------------------
    # Engine hooks
    # ------------------------------------------------------------------

    def on_app_failed(self, app_name: str) -> None:
        """Arm the watchdog after ``app_name`` entered FAILED.

        No-op when disabled, when the app opted out, when a watchdog restart of
        this app is already in progress (the failure it itself produced), or
        when a retry is already pending for this app.
        """
        if not self.enabled:
            return
        if self.__opted_out(app_name):
            _log.debug("watchdog opted out for {app_name}; not arming.", app_name=app_name)
            return

        state = self._get_or_create_state(app_name)

        if state.restart_in_progress:
            # This is the failure the watchdog's own restart produced; its retry
            # loop already owns the next-step decision. Do not double-arm.
            return

        if app_name in self.__pending:
            # A retry is already scheduled; do not stack a second one.
            return

        if state.given_up:
            # Already exhausted; wait for manual restart / reload to clear it.
            return

        state.last_failure_at = self.__now()
        self.__schedule_retry(app_name)

    def on_reload_event(self, touched: list[str], failed: list[str]) -> None:
        """Reconcile watchdog state after a reload cascade.

        A reload is fresh user intent / new code, so first every touched app's
        pending retry is cancelled and its backoff reset — the watchdog never
        fights the reload pipeline nor double-counts a reload as an extra
        failure. Then any app the reload left FAILED is re-armed from a CLEAN
        slate, so a reload that regresses an app kicks off a fresh backoff
        episode (attempt #1), not a continuation of a pre-reload one.

        ``touched`` is every app the cascade started/terminated; ``failed`` is
        the subset that ended FAILED.
        """
        if not self.enabled:
            return
        for app_name in touched:
            self.__cancel_pending(app_name)
            self.__reset_state(app_name)
        for app_name in failed:
            self.on_app_failed(app_name)

    def on_manual_restart(self, app_name: str) -> None:
        """Reset watchdog state after a manual restart (user intent wins).

        Cancels any pending retry and clears backoff so the next failure starts
        the schedule from the beginning. No-op while the watchdog is driving its
        OWN restart of this app (that path must not reset its own in-flight
        backoff episode).
        """
        if not self.enabled:
            return
        state = self.__states.get(app_name)
        if state is not None and state.restart_in_progress:
            return
        self.__cancel_pending(app_name)
        self.__reset_state(app_name)

    async def stop(self) -> None:
        """Cancel all pending retries (engine shutdown)."""
        for task in list(self.__pending.values()):
            task.cancel()
        self.__pending.clear()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def __reset_state(self, app_name: str) -> None:
        state = self.__states.get(app_name)
        if state is None:
            return
        state.attempts = 0
        state.given_up = False

    def __cancel_pending(self, app_name: str) -> None:
        task = self.__pending.pop(app_name, None)
        if task is not None and not task.done():
            task.cancel()

    def __schedule_retry(self, app_name: str) -> None:
        state = self._get_or_create_state(app_name)
        attempt_index = state.attempts  # 0-based index of the upcoming attempt
        backoff = self.backoff_for_attempt(attempt_index)
        _log.info(
            "watchdog scheduling restart #{attempt} for {app_name} in {backoff:.0f}s",
            attempt=attempt_index + 1,
            app_name=app_name,
            backoff=backoff,
        )

        async def _runner() -> None:
            try:
                await self.__sleep(backoff)
                await self.__attempt_restart(app_name, attempt_index, backoff)
            except asyncio.CancelledError:
                _log.debug("watchdog retry for {app_name} cancelled", app_name=app_name)
                raise
            finally:
                # Clear our own slot only if it still points at this task, so we
                # don't clobber a retry scheduled by a later failure.
                existing = self.__pending.get(app_name)
                if existing is not None and existing.done():
                    self.__pending.pop(app_name, None)

        task = asyncio.get_running_loop().create_task(_runner(), name=f"watchdog_retry_{app_name}")
        self.__pending[app_name] = task

    async def __attempt_restart(self, app_name: str, attempt_index: int, backoff: float) -> None:
        state = self._get_or_create_state(app_name)
        attempt_number = attempt_index + 1
        state.attempts = attempt_number
        state.last_restart_at = self.__now()
        state.restart_in_progress = True
        _log.warning(
            "watchdog restart attempt {attempt}/{max} for {app_name}",
            attempt=attempt_number,
            max=self.max_retries,
            app_name=app_name,
        )
        try:
            result = await self.__restart_app(app_name)
        except Exception as exc:  # a restart raising must not kill the watchdog
            result = None
            error_summary = f"{type(exc).__name__}: {exc}"
            _log.exception(
                "watchdog restart of {app_name} raised",
                exc,
                app_name=app_name,
            )
        else:
            error_summary = None if result.success else result.message
        finally:
            state.restart_in_progress = False

        if result is not None and result.success:
            # Reached RUNNING — but verify stability before declaring victory.
            await self.__confirm_stability(app_name, attempt_number, backoff)
            return

        # Restart did not reach RUNNING. Either schedule the next attempt or give up.
        if attempt_number >= self.max_retries:
            self.__give_up(app_name, attempt_number, backoff, error_summary)
            return

        self.__record(app_name, attempt_number, backoff, WatchdogOutcome.RETRY_SCHEDULED, error_summary)
        self.__schedule_retry(app_name)

    async def __confirm_stability(self, app_name: str, attempt_number: int, backoff: float) -> None:
        """Wait ``stability_window`` and reset backoff only if still RUNNING."""
        if self.stability_window_seconds > 0:
            await self.__sleep(self.stability_window_seconds)

        if self.__is_app_running(app_name):
            _log.info(
                "watchdog recovered {app_name} on attempt {attempt}; backoff reset",
                app_name=app_name,
                attempt=attempt_number,
            )
            self.__record(app_name, attempt_number, backoff, WatchdogOutcome.RECOVERED, None)
            self.__reset_state(app_name)
            return

        # Flapped back to FAILED during the stability window. Treat as a
        # continued episode: schedule the next attempt or give up.
        _log.warning(
            "{app_name} restarted but failed the stability window; continuing backoff",
            app_name=app_name,
        )
        if attempt_number >= self.max_retries:
            self.__give_up(app_name, attempt_number, backoff, "failed stability window")
            return
        self.__record(app_name, attempt_number, backoff, WatchdogOutcome.RETRY_SCHEDULED, "failed stability window")
        self.__schedule_retry(app_name)

    def __give_up(
        self,
        app_name: str,
        attempt_number: int,
        backoff: float,
        error_summary: str | None,
    ) -> None:
        state = self._get_or_create_state(app_name)
        state.given_up = True
        _log.error(
            "watchdog exhausted {max} retries for {app_name}; leaving it FAILED. Last error: {error}",
            max=self.max_retries,
            app_name=app_name,
            error=error_summary or "(no error detail)",
        )
        self.__record(app_name, attempt_number, backoff, WatchdogOutcome.EXHAUSTED, error_summary)
        # Page the user exactly once, at the give-up point.
        run_and_forget_task(
            self.__notify_exhausted(app_name, error_summary),
            name=f"watchdog_exhausted_notify_{app_name}",
        )

    def __record(
        self,
        app_name: str,
        attempt_number: int,
        backoff: float,
        outcome: WatchdogOutcome,
        error_summary: str | None,
    ) -> None:
        record = WatchdogRestartRecord(
            app_name=app_name,
            timestamp=self.__now(),
            attempt=attempt_number,
            max_attempts=self.max_retries,
            backoff_seconds=backoff,
            outcome=outcome,
            error_summary=error_summary,
        )
        self.__history.append(record)
        # Durably persist the restart record (write-behind, no-op
        # when history persistence is disabled). Guarded so a persistence hiccup
        # never disturbs the retry loop.
        persistence = get_history_persistence()
        if persistence is not None:
            persistence.record_watchdog_restart(record)
