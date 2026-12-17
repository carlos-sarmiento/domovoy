"""App-failure notifications pushed to Home Assistant.

When an app enters FAILED status (at startup, after hot reload, or from a
crashed initialize()), this module emits:

- One ``domovoy_app_failed`` HA event per notification-eligible failure.
- An aggregated ``persistent_notification.create`` call after a short quiet
  window (unless disabled).
- One optional aggregated ``notify.*`` call to a user-configured service.

All calls are HA-down-tolerant: errors are logged and swallowed; nothing here
must ever delay app termination or engine startup.

Throttling (per-app, per-phase) prevents reload-loop spam before failures enter
the aggregate. The aggregation quiet window resets whenever another eligible
failure arrives.
"""

from __future__ import annotations

import asyncio
import datetime
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from domovoy.core.logging import get_logger

if TYPE_CHECKING:
    from domovoy.core.logging.ring_buffer_handler import LogEntry
    from domovoy.plugins.hass.core import HassCore

_log = get_logger(__name__)

_AGGREGATE_NOTIFICATION_ID = "domovoy_app_failures"
_MAX_FAILURE_DETAILS = 10
_MAX_ERROR_SUMMARY_CHARS = 200


@dataclass(frozen=True, slots=True)
class _PendingFailure:
    app_name: str
    phase: str
    error_summary: str | None
    timestamp: datetime.datetime


@dataclass
class AppFailureNotifier:
    """Push failure notifications to Home Assistant.

    Constructed once by ``AppEngine.__init__`` and called from two points:

    - ``__start_app_unlocked`` — when ``initialize()`` throws.
    - ``record_reload_event``  — when a reload regression is detected.

    HA-down tolerance: every public method swallows all exceptions after
    logging them. Callers never need a try/except around these calls.
    """

    enabled: bool
    persistent_notification: bool
    notify_service: str | None
    throttle: datetime.timedelta
    aggregation_window: datetime.timedelta = datetime.timedelta(seconds=2)
    # Mutable state: when did we last send a notification for this (app, phase) key?
    _last_sent: dict[str, datetime.datetime] = field(default_factory=dict)
    _pending_failures: list[_PendingFailure] = field(default_factory=list, init=False)
    _pending_hass_core: HassCore | None = field(default=None, init=False)
    _flush_task: asyncio.Task[None] | None = field(default=None, init=False)
    _flush_deadline: float | None = field(default=None, init=False)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def notify_app_failed(
        self,
        *,
        hass_core: HassCore | None,
        app_name: str,
        app_name_for_logs: str,
        phase: str,
        error_summary: str | None,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        """Emit the per-app event and queue ``app_name`` for notification.

        Args:
            hass_core: Engine-level HA connection (``None`` when HA is disabled).
            app_name: Short app name (used in the notification).
            app_name_for_logs: ``ClassName.app_name`` for log messages.
            phase: Human label for where the failure occurred (``initialize``,
                ``finalize``, ``callback``, ``reload``).
            error_summary: First exception line, or ``None`` if unavailable.
            timestamp: When the failure occurred; defaults to now (UTC).

        """
        if not self.enabled:
            return

        ts = timestamp or datetime.datetime.now(tz=datetime.UTC)
        throttle_key = f"{app_name}:{phase}"

        if self._is_throttled(throttle_key, ts):
            _log.debug(
                "suppressing duplicate failure notification for {app_name} (phase={phase}, throttle={t}s)",
                app_name=app_name_for_logs,
                phase=phase,
                t=self.throttle.total_seconds(),
            )
            return

        self._last_sent[throttle_key] = ts

        if hass_core is None:
            _log.warning(
                "app {app_name} failed ({phase}); HA not configured — notification logged only. {error}",
                app_name=app_name_for_logs,
                phase=phase,
                error=error_summary or "(no error detail)",
            )
            return

        if not hass_core.is_connected():
            _log.warning(
                "app {app_name} failed ({phase}); HA not connected — notification logged only. {error}",
                app_name=app_name_for_logs,
                phase=phase,
                error=error_summary or "(no error detail)",
            )
            return

        await self._fire_event(hass_core, app_name, phase, error_summary, ts)

        if not self.persistent_notification and not self.notify_service:
            return

        self._pending_failures.append(
            _PendingFailure(
                app_name=app_name,
                phase=phase,
                error_summary=error_summary,
                timestamp=ts,
            ),
        )
        self._pending_hass_core = hass_core

        if self.aggregation_window <= datetime.timedelta(0):
            await self.flush_pending()
            return

        loop = asyncio.get_running_loop()
        self._flush_deadline = loop.time() + self.aggregation_window.total_seconds()
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(
                self._flush_after_quiet_window(),
                name="domovoy_failure_notification_flush",
            )

    async def notify_event_loop_blocked(
        self,
        *,
        hass_core: HassCore | None,
        app_name: str,
        duration_seconds: float,
        location: str | None,
        timestamp: datetime.datetime | None = None,
    ) -> None:
        """Alert that ``app_name`` blocked the shared event loop.

        Uses the same channels and per-key throttle as app failures but is not
        gated by ``on_app_failed``: the loop monitor has its own ``notify``
        switch. Fires ``domovoy_event_loop_blocked`` rather than
        ``domovoy_app_failed`` because the app is still running.
        """
        ts = timestamp or datetime.datetime.now(tz=datetime.UTC)
        throttle_key = f"{app_name}:event_loop_blocked"
        if self._is_throttled(throttle_key, ts):
            return
        if hass_core is None or not hass_core.is_connected():
            return
        self._last_sent[throttle_key] = ts

        where = location or "(location unknown)"
        try:
            await hass_core.fire_event(
                "domovoy_event_loop_blocked",
                {
                    "app_name": app_name,
                    "duration_seconds": round(duration_seconds, 3),
                    "location": location,
                    "timestamp": ts.isoformat(),
                },
            )
        except Exception as e:
            _log.warning(
                "failed to fire domovoy_event_loop_blocked event for {app_name}: {error}",
                app_name=app_name,
                error=e,
            )

        title = f"Domovoy: {app_name} blocked the event loop"
        message = (
            f"**{app_name}** blocked the shared event loop for {duration_seconds:.2f}s at `{where}`. "
            "While the loop is blocked no other app runs. Make the call non-blocking "
            "(an async API, or `self.utils.run_in_executor` for blocking libraries)."
        )
        await self._send_persistent_notification(
            hass_core,
            app_name,
            title,
            message,
            notification_id=f"domovoy_event_loop_blocked_{app_name}",
        )
        await self._send_notify_service(hass_core, app_name, title, message)

    async def flush_pending(self) -> None:
        """Flush queued failures as one notification and stop the debounce task."""
        current_task = asyncio.current_task()
        flush_task = self._flush_task
        self._flush_deadline = None

        if flush_task is not None and flush_task is not current_task and not flush_task.done():
            flush_task.cancel()
            try:
                await flush_task
            except asyncio.CancelledError:
                pass

        if self._flush_task is flush_task:
            self._flush_task = None

        if not self._pending_failures:
            return

        failures = self._pending_failures
        hass_core = self._pending_hass_core
        self._pending_failures = []
        self._pending_hass_core = None

        if hass_core is None or not hass_core.is_connected():
            _log.warning(
                "{count} queued app failure(s) could not be notified because HA is unavailable",
                count=len(failures),
            )
            return

        title, message = self._build_aggregate_message(failures)
        await self._send_persistent_notification(
            hass_core,
            "aggregate",
            title,
            message,
            notification_id=_AGGREGATE_NOTIFICATION_ID,
        )
        await self._send_notify_service(hass_core, "aggregate", title, message)

    async def send_error_digest(
        self,
        *,
        hass_core: HassCore | None,
        digest: dict[str, dict[str, object]],
    ) -> None:
        """Send a daily error digest grouped by app.

        Args:
            hass_core: Engine-level HA connection (``None`` when HA is disabled).
            digest: Output of ``group_errors_by_app()``.  Keys are app names,
                values are lists of grouped error records.  An empty digest
                dict sends no notification.

        """
        if not digest:
            # No errors in the lookback window; send nothing.
            _log.debug("error digest empty; no notification sent")
            return

        if hass_core is None:
            _log.info(
                "error digest available but HA not configured. {count} apps with errors",
                count=len(digest),
            )
            return

        if not hass_core.is_connected():
            _log.warning(
                "error digest available but HA not connected. {count} apps with errors",
                count=len(digest),
            )
            return

        title, message = _build_digest_message(digest)

        await self._send_persistent_notification(
            hass_core,
            "domovoy_error_digest",
            title,
            message,
        )
        await self._send_notify_service(hass_core, "domovoy_error_digest", title, message)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _is_throttled(self, throttle_key: str, now: datetime.datetime) -> bool:
        last = self._last_sent.get(throttle_key)
        if last is None:
            return False
        return (now - last) < self.throttle

    async def _flush_after_quiet_window(self) -> None:
        """Wait until no new failures arrive, then flush the aggregate."""
        current_task = asyncio.current_task()
        try:
            while self._flush_deadline is not None:
                deadline = self._flush_deadline
                delay = max(0.0, deadline - asyncio.get_running_loop().time())
                await asyncio.sleep(delay)
                if self._flush_deadline != deadline:
                    continue
                await self.flush_pending()
                return
        except Exception as e:
            _log.warning(
                "unexpected failure while flushing aggregated app notifications: {error}",
                error=e,
            )
        finally:
            if self._flush_task is current_task:
                self._flush_task = None

    @staticmethod
    def _build_aggregate_message(
        failures: list[_PendingFailure],
    ) -> tuple[str, str]:
        count = len(failures)
        title = f"Domovoy: {count} app failure{'s' if count != 1 else ''}"
        first_ts = failures[0].timestamp.strftime("%Y-%m-%d %H:%M:%S UTC")
        last_ts = failures[-1].timestamp.strftime("%Y-%m-%d %H:%M:%S UTC")
        lines = [f"{count} app failure(s) were reported between {first_ts} and {last_ts}.", ""]

        for failure in failures[:_MAX_FAILURE_DETAILS]:
            error_line = (failure.error_summary or "(no error detail available)").replace("\n", " ")
            error_line = error_line[:_MAX_ERROR_SUMMARY_CHARS]
            lines.append(f"- **{failure.app_name}** ({failure.phase}): {error_line}")

        omitted = count - _MAX_FAILURE_DETAILS
        if omitted > 0:
            lines.extend(["", f"… and {omitted} more failure(s)."])

        return title, "\n".join(lines)

    async def _send_persistent_notification(
        self,
        hass_core: HassCore,
        app_name: str,
        title: str,
        message: str,
        *,
        notification_id: str | None = None,
    ) -> None:
        if not self.persistent_notification:
            return
        notification_id = notification_id or f"domovoy_app_failed_{app_name}"
        try:
            await hass_core.call_service(
                domain="persistent_notification",
                service="create",
                service_data={
                    "title": title,
                    "message": message,
                    "notification_id": notification_id,
                },
            )
        except Exception as e:
            _log.warning(
                "failed to create persistent_notification for {app_name}: {error}",
                app_name=app_name,
                error=e,
            )

    async def _send_notify_service(
        self,
        hass_core: HassCore,
        app_name: str,
        title: str,
        message: str,
    ) -> None:
        if not self.notify_service:
            return
        # Parse "notify.mobile_app_pixel" -> domain="notify", service="mobile_app_pixel"
        parts = self.notify_service.split(".", 1)
        if len(parts) != 2:
            _log.warning(
                "notify_service {svc!r} is not in 'domain.service' format; skipping.",
                svc=self.notify_service,
            )
            return
        domain, service = parts
        try:
            await hass_core.call_service(
                domain=domain,
                service=service,
                service_data={"title": title, "message": message},
            )
        except Exception as e:
            _log.warning(
                "failed to call notify service {svc!r} for {app_name}: {error}",
                svc=self.notify_service,
                app_name=app_name,
                error=e,
            )

    async def _fire_event(
        self,
        hass_core: HassCore,
        app_name: str,
        phase: str,
        error_summary: str | None,
        ts: datetime.datetime,
    ) -> None:
        try:
            await hass_core.fire_event(
                "domovoy_app_failed",
                {
                    "app_name": app_name,
                    "phase": phase,
                    "error_summary": error_summary,
                    "timestamp": ts.isoformat(),
                },
            )
        except Exception as e:
            _log.warning(
                "failed to fire domovoy_app_failed event for {app_name}: {error}",
                app_name=app_name,
                error=e,
            )


def build_notifier_from_config(config: FailureNotificationsConfig) -> AppFailureNotifier:
    """Construct an ``AppFailureNotifier`` from the config dataclass."""
    throttle = _parse_throttle(config.throttle)
    aggregation_window = _parse_aggregation_window(config.aggregation_window)
    return AppFailureNotifier(
        enabled=config.on_app_failed,
        persistent_notification=config.persistent_notification,
        notify_service=config.notify_service,
        throttle=throttle,
        aggregation_window=aggregation_window,
    )


def _parse_throttle(throttle_str: str) -> datetime.timedelta:
    """Parse a throttle string like ``"15m"`` into a ``timedelta``.

    Falls back to 15 minutes on parse error and logs a warning. We do this
    here rather than in the config validator so the engine does not fail to
    start over a bad throttle value — the default keeps the feature working.
    """
    try:
        from domovoy.applications.types import Interval  # noqa: PLC0415

        return Interval.parse(throttle_str).to_timedelta()
    except (ValueError, AttributeError) as e:
        _log.warning(
            "invalid throttle value {t!r}; defaulting to 15m. {error}",
            t=throttle_str,
            error=e,
        )
        return datetime.timedelta(minutes=15)


def _parse_aggregation_window(window_str: str) -> datetime.timedelta:
    """Parse the aggregation quiet window, falling back to two seconds."""
    try:
        from domovoy.applications.types import Interval  # noqa: PLC0415

        return Interval.parse(window_str).to_timedelta()
    except (ValueError, AttributeError) as e:
        _log.warning(
            "invalid aggregation_window value {window!r}; defaulting to 2s. {error}",
            window=window_str,
            error=e,
        )
        return datetime.timedelta(seconds=2)


def group_errors_by_app(
    entries: list[LogEntry],
    hours: float = 24.0,
) -> dict[str, dict[str, object]]:
    """Group ERROR+ log entries by app_name with aggregated counts and samples.

    Reused from MCP ``get_recent_errors_summary`` to keep grouping logic
    in one place. Returns a dict mapping app_name → grouped record.
    Each record contains error_count, first/last occurrence timestamps, and a sample
    message (the most recent error).

    Returns an empty dict if no errors were found in the window.
    """
    import logging  # noqa: PLC0415

    cutoff = datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(hours=hours)

    # Group by app_name (None entries are attributed to the engine)
    per_app: dict[str, dict[str, object]] = {}
    for entry in entries:
        if entry.timestamp < cutoff:
            continue
        if entry.level_no < logging.ERROR:  # Only ERROR and above
            continue

        key = entry.app_name or "__engine__"
        if key not in per_app:
            per_app[key] = {
                "app_name": key,
                "error_count": 0,
                "first_occurrence": entry.timestamp,
                "last_occurrence": entry.timestamp,
                "sample_message": entry.message,
            }
        rec = per_app[key]
        error_count = rec.get("error_count", 0)
        if isinstance(error_count, int):
            rec["error_count"] = error_count + 1
        first = rec.get("first_occurrence", entry.timestamp)
        if isinstance(first, datetime.datetime):
            rec["first_occurrence"] = min(first, entry.timestamp)
        last = rec.get("last_occurrence", entry.timestamp)
        if isinstance(last, datetime.datetime) and entry.timestamp > last:
            rec["last_occurrence"] = entry.timestamp
            rec["sample_message"] = entry.message

    # Serialize timestamps and truncate sample messages
    def _error_count_key(r: dict[str, object]) -> int:
        count = r.get("error_count", 0)
        return count if isinstance(count, int) else 0

    sorted_rows = sorted(
        per_app.values(),
        key=_error_count_key,
        reverse=True,
    )
    for row in sorted_rows:
        first_ts = row.get("first_occurrence")
        last_ts = row.get("last_occurrence")
        if isinstance(first_ts, datetime.datetime):
            row["first_occurrence"] = first_ts.isoformat()
        if isinstance(last_ts, datetime.datetime):
            row["last_occurrence"] = last_ts.isoformat()
        msg = row.get("sample_message", "")
        row["sample_message"] = str(msg)[:200]

    # Return dict keyed by app name for easier formatting
    return {str(row.get("app_name", "unknown")): row for row in sorted_rows}


def _build_digest_message(
    digest: dict[str, dict[str, object]],
) -> tuple[str, str]:
    """Build a human-readable error digest message from grouped errors."""
    title = "Domovoy: Daily Error Digest"

    lines = [
        "# Daily Error Summary",
        "",
    ]

    for app_name in sorted(digest.keys()):
        rec = digest[app_name]
        count = rec.get("error_count", 0)
        sample = rec.get("sample_message", "(no message)")
        lines.append(f"## {app_name}: {count} error(s)")
        lines.append(f"Sample: {sample}")
        lines.append("")

    message = "\n".join(lines).strip()
    return title, message


# Late import to avoid a circular import cycle:
# configuration.py imports nothing from this module; this module imports
# FailureNotificationsConfig from configuration.py at module-eval time so
# build_notifier_from_config's type signature resolves at import.
from domovoy.core.configuration import FailureNotificationsConfig  # noqa: E402
