"""Structured hot-reload event history.

This module defines the serializable record types and the bounded buffer that
answer "did my last save take, which apps restarted, which failed, and is the
house still running the old code?".

Design notes for dependent features:

- ``ReloadEvent`` and ``AppReloadOutcome`` are plain, JSON-serializable frozen
  dataclasses. This is deliberate so history persistence (SQLite) can store
  and reload records without a schema translation layer, the health device
  (``sensor.domovoy_last_reload``) can read the latest event's summary/status,
  and the dashboard / ops CLI can render the history. Use
  ``to_dict()`` for both wire formats and persistence.
- ``ReloadOutcome`` and ``AppReloadStatus`` are open string enums. New outcome
  reasons can be added without a migration.
- ``old_code_still_running`` is the single most valuable signal: it is ``True``
  when a syntax/import failure aborted the module reload, so the apps kept
  running their *previous* code. Failure notifications key their
  reload-regression push off ``regressed_apps`` (apps that were RUNNING before
  the reload and FAILED after).
"""

from __future__ import annotations

import datetime
from collections import deque
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

# Default number of reload events to retain in memory. Small: a reload is an
# infrequent, coarse-grained event compared to callbacks.
DEFAULT_RELOAD_HISTORY_SIZE = 50

# Per-record cap for the captured first-error line (characters). A single fat
# traceback line must not dominate the reload-history memory budget.
DEFAULT_ERROR_LINE_MAX_CHARS = 2048


class ReloadOutcome(StrEnum):
    """Terminal outcome of a whole reload cascade.

    - ``OK``: every affected app came back RUNNING.
    - ``PARTIAL``: at least one app failed but the module reload itself
      completed (new code is loaded).
    - ``ABORTED``: a syntax/import failure stopped the module reload; the apps
      kept running their PREVIOUS code (``old_code_still_running`` is ``True``).
    - ``NOOP``: nothing was actually reloaded (e.g. change did not touch an
      ``_apps`` file).
    """

    OK = "ok"
    PARTIAL = "partial"
    ABORTED = "aborted"
    NOOP = "noop"


class AppReloadStatus(StrEnum):
    """Per-app outcome across one reload cascade."""

    RUNNING = "running"
    FAILED = "failed"
    # The app existed before the reload but is no longer registered afterwards
    # (its file was deleted, or its registration was removed).
    REMOVED = "removed"


class ReloadTrigger(StrEnum):
    """How the reload was initiated."""

    FILE_CHANGE = "file_change"
    FILE_DELETION = "file_deletion"
    ON_DEMAND = "on_demand"


def truncate_line(text: str, max_chars: int) -> str:
    """Clamp a single error line to ``max_chars`` characters."""
    if max_chars >= 0 and len(text) > max_chars:
        suffix = f"... [truncated, {len(text)} chars]"
        keep = max(0, max_chars - len(suffix))
        return text[:keep] + suffix
    return text


def first_error_line(exc: BaseException, max_chars: int = DEFAULT_ERROR_LINE_MAX_CHARS) -> str:
    """Render an exception as a single, human-usable first-error line.

    Never raises: a broken ``__str__`` degrades to the type name.
    """
    try:
        message = str(exc)
    except Exception:
        message = ""
    rendered = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    # Collapse to the first physical line; module reloads surface multi-line
    # tracebacks and we only want the headline here.
    rendered = rendered.splitlines()[0] if rendered else rendered
    return truncate_line(rendered, max_chars)


@dataclass(frozen=True, kw_only=True)
class AppReloadOutcome:
    """Per-app result of a single reload cascade. Serializable."""

    app_name: str
    status: AppReloadStatus
    status_before: str | None = None
    first_error_line: str | None = None

    @property
    def regressed(self) -> bool:
        """True when the app was RUNNING before the reload and FAILED after.

        This is the reload-regression signal failure notifications fire on.
        """
        return self.status_before == AppReloadStatus.RUNNING and self.status == AppReloadStatus.FAILED

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = str(self.status)
        data["regressed"] = self.regressed
        return data


@dataclass(frozen=True, kw_only=True)
class ReloadEvent:
    """One recorded hot-reload cascade. Serializable (see module docstring)."""

    reload_id: int
    timestamp: datetime.datetime
    trigger: ReloadTrigger
    trigger_files: list[str] = field(default_factory=list)
    modules_reloaded: list[str] = field(default_factory=list)
    apps_terminated: list[str] = field(default_factory=list)
    apps_started: list[str] = field(default_factory=list)
    app_outcomes: list[AppReloadOutcome] = field(default_factory=list)
    outcome: ReloadOutcome = ReloadOutcome.OK
    old_code_still_running: bool = False
    first_error_line: str | None = None
    duration_ms: float = 0.0

    @property
    def regressed_apps(self) -> list[AppReloadOutcome]:
        """Apps that were RUNNING before the reload and FAILED after."""
        return [o for o in self.app_outcomes if o.regressed]

    @property
    def failed_apps(self) -> list[AppReloadOutcome]:
        return [o for o in self.app_outcomes if o.status == AppReloadStatus.FAILED]

    def summary_line(self) -> str:
        """One-line human summary suitable for a boxed INFO log or notification."""
        trigger_desc = ", ".join(self.trigger_files) or "(no files)"
        if self.outcome == ReloadOutcome.ABORTED:
            err = self.first_error_line or "import/syntax error"
            return (
                f"Reload #{self.reload_id} of {trigger_desc} ABORTED: {err} "
                f"— apps still running PREVIOUS code ({self.duration_ms:.0f}ms)"
            )
        if self.outcome == ReloadOutcome.NOOP:
            return f"Reload #{self.reload_id} of {trigger_desc}: no apps affected ({self.duration_ms:.0f}ms)"

        ok = [o.app_name for o in self.app_outcomes if o.status == AppReloadStatus.RUNNING]
        failed = self.failed_apps
        parts = [f"{len(ok)} app(s) restarted OK"]
        if ok:
            parts[-1] += f" ({', '.join(ok)})"
        if failed:
            failed_desc = ", ".join(
                f"{o.app_name}: {o.first_error_line}" if o.first_error_line else o.app_name for o in failed
            )
            parts.append(f"{len(failed)} FAILED ({failed_desc})")
        return f"Reload #{self.reload_id} of {trigger_desc}: {', '.join(parts)} in {self.duration_ms:.0f}ms"

    def to_dict(self) -> dict[str, Any]:
        return {
            "reload_id": self.reload_id,
            "timestamp": self.timestamp.isoformat(),
            "trigger": str(self.trigger),
            "trigger_files": list(self.trigger_files),
            "modules_reloaded": list(self.modules_reloaded),
            "apps_terminated": list(self.apps_terminated),
            "apps_started": list(self.apps_started),
            "app_outcomes": [o.to_dict() for o in self.app_outcomes],
            "outcome": str(self.outcome),
            "old_code_still_running": self.old_code_still_running,
            "first_error_line": self.first_error_line,
            "duration_ms": self.duration_ms,
            "summary": self.summary_line(),
        }


@dataclass
class ReloadHistory:
    """Bounded ring of recent reload events (newest last)."""

    maxlen: int = DEFAULT_RELOAD_HISTORY_SIZE
    records: deque[ReloadEvent] = field(default_factory=deque)

    def __post_init__(self) -> None:
        # field(default_factory) cannot take maxlen, so rebuild the deque bound.
        self.records = deque(self.records, maxlen=self.maxlen)

    def append(self, record: ReloadEvent) -> None:
        self.records.append(record)

    def recent(self, limit: int | None = None) -> list[ReloadEvent]:
        """Return newest-first records, optionally capped at ``limit``."""
        ordered = list(reversed(self.records))
        if limit is not None and limit >= 0:
            return ordered[:limit]
        return ordered

    def latest(self) -> ReloadEvent | None:
        """Most recent reload event, or ``None`` if none recorded yet."""
        if not self.records:
            return None
        return self.records[-1]

    def __len__(self) -> int:
        return len(self.records)
