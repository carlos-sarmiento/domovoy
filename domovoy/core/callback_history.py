"""Per-callback invocation history.

This module defines the serializable record type and the bounded per-callback
buffer used to answer "why did (or didn't) this callback fire?".

Design notes for dependent features:

- ``CallbackInvocation`` is a plain, JSON-serializable frozen dataclass. This is
  deliberate so history persistence (SQLite) can store and reload records
  without a schema translation layer, and the watchdog can read the
  failure history programmatically. Use ``to_dict()`` for both wire formats and
  persistence.
- ``CallbackOutcome`` is an open string enum. New skip reasons (e.g.
  listener filters producing ``SKIPPED_FILTERED``) are already part
  of the schema, so recording them later needs no migration.
- ``skip_reason`` carries a free-form human explanation for skipped outcomes
  (the exact status the app was in, or the filter that rejected the event).
"""

from __future__ import annotations

import datetime
from collections import deque
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

# Per-record payload truncation ceiling. Trigger summaries / payload reprs are
# clamped to this many characters so a single fat event cannot blow up memory.
DEFAULT_PAYLOAD_MAX_CHARS = 1024

# How many invocation records to keep per callback. Small by default: this runs
# on the hot path for every callback in the system.
DEFAULT_HISTORY_SIZE = 20

# Traceback tail cap (characters). Errors keep only the tail of the formatted
# traceback so a deep stack cannot dominate the per-engine memory budget.
DEFAULT_TRACEBACK_TAIL_CHARS = 2048


class CallbackOutcome(StrEnum):
    """Terminal outcome of a single callback invocation attempt.

    Open by design: ``SKIPPED_FILTERED`` is reserved for listener
    filters, which can populate it without any schema change.
    """

    OK = "ok"
    ERROR = "error"
    SKIPPED_NOT_RUNNING = "skipped_not_running"
    SKIPPED_FILTERED = "skipped_filtered"
    # A scheduled run the scheduler declined to start, either because
    # the previous run of the same job was still in flight (overlap) or because
    # it woke up past the job's misfire grace window (missed).
    SKIPPED_OVERLAP = "skipped_overlap"
    SKIPPED_MISSED = "skipped_missed"


def truncate_repr(value: Any, max_chars: int) -> str:  # noqa: ANN401 - deliberately reprs arbitrary payloads
    """Render ``value`` as a repr string clamped to ``max_chars``.

    Never raises: a broken ``__repr__`` degrades to a placeholder rather than
    taking down the callback that triggered instrumentation.
    """
    try:
        text = repr(value)
    except Exception as exc:
        text = f"<unrepresentable: {type(exc).__name__}>"

    if max_chars >= 0 and len(text) > max_chars:
        # Keep the head; mark the elision so consumers know it was cut.
        suffix = f"... [truncated, {len(text)} chars]"
        keep = max(0, max_chars - len(suffix))
        return text[:keep] + suffix
    return text


def truncate_text(text: str, max_chars: int) -> str:
    """Clamp already-string content to the last ``max_chars`` characters.

    Used for traceback tails, where the tail (innermost frames) is the useful
    part.
    """
    if max_chars >= 0 and len(text) > max_chars:
        return f"... [head truncated, {len(text)} chars]\n" + text[-max_chars:]
    return text


@dataclass(frozen=True, kw_only=True)
class CallbackInvocation:
    """One recorded callback invocation attempt.

    Serializable (see module docstring). ``duration_ms`` is ``None`` for skips
    that never entered the callback body.
    """

    timestamp: datetime.datetime
    callback_id: str
    outcome: CallbackOutcome
    duration_ms: float | None = None
    trigger_summary: str | None = None
    payload: str | None = None
    exception_repr: str | None = None
    traceback_tail: str | None = None
    skip_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["timestamp"] = self.timestamp.isoformat()
        data["outcome"] = str(self.outcome)
        return data


@dataclass
class CallbackHistory:
    """Bounded ring of recent invocations for a single callback."""

    maxlen: int = DEFAULT_HISTORY_SIZE
    records: deque[CallbackInvocation] = field(default_factory=deque)

    def __post_init__(self) -> None:
        # Rebuild the deque with the configured bound. field(default_factory)
        # cannot take maxlen, so apply it here.
        self.records = deque(self.records, maxlen=self.maxlen)

    def append(self, record: CallbackInvocation) -> None:
        self.records.append(record)

    def recent(self, limit: int | None = None) -> list[CallbackInvocation]:
        """Return newest-first records, optionally capped at ``limit``."""
        ordered = list(reversed(self.records))
        if limit is not None and limit >= 0:
            return ordered[:limit]
        return ordered

    def __len__(self) -> int:
        return len(self.records)
