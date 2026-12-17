"""Write-behind persistent run/log history.

``HistoryPersistence`` is an engine-owned service that durably records four kinds
of operational history into the SQLite database owned by :class:`StorageCore`:

- callback invocations (``CallbackInvocation``),
- hot-reload events (``ReloadEvent``),
- watchdog restarts (``WatchdogRestartRecord``), and
- WARNING+ log entries from the ring buffer (``LogEntry``).

Design (see also the history persistence section of CLAUDE.md):

- **Zero-footprint default.** The whole thing is opt-in via
  ``history_persistence.enabled`` (default false). When disabled, nothing is
  constructed and no rows are ever written.
- **Write-behind, never blocks the hot path.** Record sites call the cheap
  ``record_*`` methods, which only append to an in-memory queue under a lock —
  they never touch SQLite. A background asyncio task drains the queue into the
  database every ``flush_interval_seconds``. So even a pathologically slow
  storage executor cannot stall a callback, a reload, or a log emit.
- **Bounded queue.** The queue is capped at ``max_queue_size``; on overflow the
  oldest queued records are dropped (with a throttled WARNING) so a stalled
  executor can never grow memory without bound.
- **Retention.** Each flush also prunes by age (``retention_days``) and per-table
  row count (``max_rows_*``).
- **Failure isolation.** Every SQLite error is caught, logged, and dropped. The
  hot path, the flush loop, and the fall-through queries all degrade gracefully
  (queries fall back to memory-only) rather than crashing.
- **Fall-through queries.** ``query_logs`` / ``query_callback_history`` read
  persisted rows below the in-memory ring-buffer floor so a ``since`` that
  predates the buffer still returns durable history.

The record sites reach this service through the module-level singleton
(``get_history_persistence``) rather than a threaded constructor argument, mirror-
ing the ring-buffer handler singleton. This keeps the blast radius tiny: the
engine sets the singleton at startup and clears it on shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING, Any

import meteorjson

from domovoy.core.logging import get_logger, parse_log_level

if TYPE_CHECKING:
    from domovoy.core.callback_history import CallbackInvocation
    from domovoy.core.configuration import HistoryPersistenceConfig
    from domovoy.core.logging.ring_buffer_handler import LogEntry
    from domovoy.core.reload_history import ReloadEvent
    from domovoy.core.services.storage.core import StorageCore
    from domovoy.core.watchdog import WatchdogRestartRecord

_logger = get_logger(__name__)

# Bound on shutdown drain passes so a pathological continuous producer cannot
# hang engine stop. Shutdown emits only a bounded burst of records in practice.
_MAX_SHUTDOWN_DRAINS = 10


@dataclass(frozen=True)
class PersistedLogRow:
    """A log entry reconstructed from a persisted ``history_logs`` row.

    Shaped like ``LogEntry`` (same attributes) so the fall-through query paths
    can treat persisted and in-memory log entries uniformly.
    """

    timestamp: dt.datetime
    level: str
    level_no: int
    logger_name: str
    app_name: str | None
    message: str


# ---- module-level singleton -------------------------------------------------
#
# Set by the engine at startup (when enabled) and cleared at shutdown. Record
# sites and query paths read it via get_history_persistence(). Never raises: a
# missing/None singleton simply means persistence is off.

_history_persistence: HistoryPersistence | None = None


def set_history_persistence(instance: HistoryPersistence | None) -> None:
    global _history_persistence
    _history_persistence = instance


def get_history_persistence() -> HistoryPersistence | None:
    return _history_persistence


def clear_history_persistence() -> None:
    set_history_persistence(None)


class HistoryPersistence:
    """Write-behind persistence of run/log history into ``StorageCore``."""

    def __init__(self, storage: StorageCore, config: HistoryPersistenceConfig) -> None:
        self._storage = storage
        self._config = config
        self._log_min_level_no = parse_log_level(config.log_min_level)
        # Per-table pending row queues. Each entry is a positional tuple matching
        # StorageCore.HISTORY_COLUMNS for that table.
        self._pending: dict[str, list[tuple[object, ...]]] = {
            "history_callback_invocations": [],
            "history_reload_events": [],
            "history_watchdog_restarts": [],
            "history_logs": [],
        }
        self._max_rows = {
            "history_callback_invocations": config.max_rows_callback_invocations,
            "history_reload_events": config.max_rows_reload_events,
            "history_watchdog_restarts": config.max_rows_watchdog_restarts,
            "history_logs": config.max_rows_logs,
        }
        # A single lock guards all pending queues. Held only for the O(1) append
        # / O(n) drain of already-built tuples — never across a SQLite call.
        self._lock = Lock()
        self._flush_task: asyncio.Task[None] | None = None
        # _stopped ends the periodic flush loop; _closed (set only AFTER the
        # final shutdown drain) is what gates enqueues, so records generated
        # DURING shutdown — the crash/reload diagnostics that matter most — are
        # still captured rather than dropped between _stopped and the drain.
        self._stopped = False
        self._closed = False
        self._dropped_since_warn = 0

    # ---- lifecycle ------------------------------------------------------

    def start(self) -> None:
        """Launch the periodic flush task. Idempotent."""
        if self._flush_task is not None:
            return
        self._flush_task = asyncio.ensure_future(self._flush_loop())

    async def stop(self) -> None:
        """Stop the flush loop and flush any remaining queued records.

        Flush-on-shutdown captures records buffered since the last cycle AND any
        emitted during shutdown itself (e.g. the shutdown log lines, final
        reload/watchdog records). Enqueues stay allowed until the drain loop
        settles; only then is the queue closed.
        """
        self._stopped = True
        if self._flush_task is not None:
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flush_task
            self._flush_task = None
        # Drain until the queue settles (shutdown keeps producing a bounded
        # number of records — mostly log lines). Retention pruning is skipped on
        # shutdown to keep it cheap. The iteration cap prevents a pathological
        # continuous producer from hanging shutdown.
        for _ in range(_MAX_SHUTDOWN_DRAINS):
            if not self._has_pending():
                break
            await self._flush_once(prune=False)
        # Close the queue, then do one last drain to sweep up anything enqueued
        # between the final emptiness check and the close.
        self._closed = True
        await self._flush_once(prune=False)

    def _has_pending(self) -> bool:
        with self._lock:
            return any(self._pending.values())

    # ---- record sites (hot path — never blocks) -------------------------

    def record_callback_invocation(self, app_name: str, record: CallbackInvocation) -> None:
        """Queue a callback invocation for persistence. Cheap, non-blocking."""
        try:
            data = _dumps(record.to_dict())
            row = (app_name, record.callback_id, record.timestamp.isoformat(), str(record.outcome), data)
            self._enqueue("history_callback_invocations", row)
        except Exception as e:
            _logger.debug("history: failed to queue callback invocation: {err}", err=str(e))

    def record_reload_event(self, event: ReloadEvent) -> None:
        """Queue a reload event for persistence. Cheap, non-blocking."""
        try:
            data = _dumps(event.to_dict())
            row = (event.reload_id, event.timestamp.isoformat(), str(event.outcome), data)
            self._enqueue("history_reload_events", row)
        except Exception as e:
            _logger.debug("history: failed to queue reload event: {err}", err=str(e))

    def record_watchdog_restart(self, record: WatchdogRestartRecord) -> None:
        """Queue a watchdog restart record for persistence. Cheap, non-blocking."""
        try:
            data = _dumps(record.to_dict())
            row = (record.app_name, record.timestamp.isoformat(), str(record.outcome), data)
            self._enqueue("history_watchdog_restarts", row)
        except Exception as e:
            _logger.debug("history: failed to queue watchdog restart: {err}", err=str(e))

    def record_log_entry(self, entry: LogEntry) -> None:
        """Queue a log entry for persistence if at/above the configured floor.

        Called from the ring buffer handler's emit path, so it must be extremely
        cheap and must never raise back into logging.
        """
        # Logging path: swallow everything so a persistence hiccup never breaks
        # a log emit. contextlib.suppress keeps the "do nothing" explicit.
        with contextlib.suppress(Exception):
            if entry.level_no < self._log_min_level_no:
                return
            row = (
                entry.timestamp.isoformat(),
                entry.level,
                entry.level_no,
                entry.logger_name,
                entry.app_name,
                entry.message,
            )
            self._enqueue("history_logs", row)

    def _enqueue(self, table: str, row: tuple[object, ...]) -> None:
        if self._closed:
            return
        with self._lock:
            queue = self._pending[table]
            queue.append(row)
            overflow = len(queue) - self._config.max_queue_size
            if overflow > 0:
                # Drop oldest to keep the queue bounded under a stalled executor.
                del queue[:overflow]
                self._dropped_since_warn += overflow

    # ---- flush loop -----------------------------------------------------

    async def _flush_loop(self) -> None:
        interval = self._config.flush_interval_seconds
        while not self._stopped:
            # CancelledError from sleep propagates out to end the task (see stop()).
            await asyncio.sleep(interval)
            await self._flush_once(prune=True)

    async def _flush_once(self, *, prune: bool) -> None:
        # Swap out the pending rows under the lock, then write outside it so the
        # hot path never waits on SQLite.
        with self._lock:
            batches = {table: rows for table, rows in self._pending.items() if rows}
            for table in batches:
                self._pending[table] = []
            dropped = self._dropped_since_warn
            self._dropped_since_warn = 0

        if dropped:
            _logger.warning(
                "history: write-behind queue overflow dropped {n} record(s); "
                "storage may be slow or history volume exceeds max_queue_size={cap}",
                n=dropped,
                cap=self._config.max_queue_size,
            )

        for table, rows in batches.items():
            try:
                await self._storage.history_insert_many(table, rows)
            except Exception as e:
                _logger.warning(
                    "history: failed to persist {n} row(s) to {table}; dropping this batch: {err}",
                    n=len(rows),
                    table=table,
                    err=str(e),
                )

        if prune:
            await self._prune()

    async def _prune(self) -> None:
        older_than_iso: str | None = None
        if self._config.retention_days > 0:
            cutoff = dt.datetime.now(tz=dt.UTC) - dt.timedelta(days=self._config.retention_days)
            older_than_iso = cutoff.isoformat()

        for table, max_rows in self._max_rows.items():
            if older_than_iso is None and max_rows <= 0:
                continue
            try:
                await self._storage.history_prune(
                    table,
                    older_than_iso=older_than_iso,
                    max_rows=max_rows if max_rows > 0 else None,
                )
            except Exception as e:
                _logger.warning("history: retention prune failed for {table}: {err}", table=table, err=str(e))

    async def flush_now(self) -> None:
        """Force an immediate flush + prune. Used by tests and shutdown paths."""
        await self._flush_once(prune=True)

    # ---- fall-through queries -------------------------------------------

    async def query_logs(
        self,
        *,
        app_name: str | None = None,
        min_level: int | None = None,
        before: dt.datetime | None = None,
        since: dt.datetime | None = None,
        contains: str | None = None,
        limit: int = 100,
    ) -> list[PersistedLogRow]:
        """Return persisted log rows newest-first, for fall-through below the buffer.

        ``before`` bounds the query to rows strictly older than the in-memory
        buffer floor so persisted rows never duplicate what the ring buffer still
        holds. All filters mirror the in-memory ``get_entries`` / ``get_logs``
        semantics. Returns an empty list on any storage error (memory-only
        degrade).
        """
        clauses: list[str] = []
        params: list[object] = []
        if min_level is not None:
            clauses.append("level_no >= ?")
            params.append(min_level)
        if since is not None:
            clauses.append("ts >= ?")
            params.append(since.isoformat())
        if before is not None:
            clauses.append("ts < ?")
            params.append(before.isoformat())
        where = " AND ".join(clauses)

        try:
            rows = await self._storage.history_query(
                "history_logs",
                columns=("ts", "level", "level_no", "logger_name", "app_name", "message"),
                where=where,
                params=tuple(params),
                order_by="ts DESC, id DESC",
                # Over-fetch when app/contains post-filters are present so the
                # cap still yields up to `limit` matches when possible.
                limit=None if (app_name is not None or contains is not None) else limit,
            )
        except Exception as e:
            _logger.debug("history: query_logs failed, degrading to memory-only: {err}", err=str(e))
            return []

        result: list[PersistedLogRow] = []
        needle = contains.lower() if contains is not None else None
        for ts, level, level_no, logger_name, row_app, message in rows:
            row_app_str = str(row_app) if row_app is not None else None
            message_str = str(message)
            if app_name is not None and not _app_name_matches(row_app_str, app_name):
                continue
            if needle is not None and needle not in message_str.lower():
                continue
            result.append(
                PersistedLogRow(
                    timestamp=_parse_ts(ts),
                    level=str(level),
                    level_no=int(str(level_no)),
                    logger_name=str(logger_name),
                    app_name=row_app_str,
                    message=message_str,
                ),
            )
            if len(result) >= limit:
                break
        return result

    async def query_callback_history(
        self,
        app_name: str,
        callback_id: str,
        *,
        before: dt.datetime | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return persisted callback-invocation dicts newest-first for fall-through.

        ``before`` bounds to rows older than the in-memory floor. Each returned
        dict is the original ``CallbackInvocation.to_dict()`` payload. Returns an
        empty list on any storage error.
        """
        clauses = ["app_name = ?", "callback_id = ?"]
        params: list[object] = [app_name, callback_id]
        if before is not None:
            clauses.append("ts < ?")
            params.append(before.isoformat())
        where = " AND ".join(clauses)

        try:
            rows = await self._storage.history_query(
                "history_callback_invocations",
                columns=("data",),
                where=where,
                params=tuple(params),
                order_by="ts DESC, id DESC",
                limit=limit,
            )
        except Exception as e:
            _logger.debug("history: query_callback_history failed: {err}", err=str(e))
            return []

        out: list[dict[str, Any]] = []
        for (data,) in rows:
            try:
                out.append(meteorjson.loads(str(data)))
            except meteorjson.JSONDecodeError:  # pragma: no cover - defensive; we wrote it
                continue
        return out


# ---- fall-through merge helpers ---------------------------------------------
#
# These are the single implementation of the "ring buffer falls through to
# persistent history when `since` predates the buffer" behaviour, shared by the
# GraphQL `logs` resolver and the MCP `get_logs` / `get_callback_history` tools
# so neither call site is forked. Each takes the already-computed in-memory
# result plus the query params, and appends deduped persistent rows below the
# buffer floor.
#
# Ordering contract: results are NEWEST-FIRST. In-memory entries (the most
# recent) come first; persisted fall-through rows (older, below the buffer floor)
# are appended after them, themselves newest-first. Dedupe key for logs is
# (timestamp_iso, logger_name, message); for callback history it is
# (timestamp_iso, callback_id, outcome).


async def merge_logs_with_history(
    in_memory: list[Any],
    *,
    floor: dt.datetime | None,
    app_name: str | None,
    min_level: int | None,
    since: dt.datetime | None,
    contains: str | None,
    limit: int,
) -> list[Any]:
    """Merge in-memory log entries with persistent fall-through rows.

    ``in_memory`` is the newest-first list already produced by the ring buffer
    (and post-filtered for ``since``/``contains``). ``floor`` is the buffer's
    oldest retained timestamp (``None`` when the buffer is empty). Fall-through
    only fires when persistence is enabled AND ``since`` predates ``floor`` (or
    the buffer is empty). Returns at most ``limit`` entries, newest-first.
    """
    persistence = get_history_persistence()
    if persistence is None:
        return in_memory[:limit]

    # Only reach into history when the request could return rows older than the
    # buffer holds: since is None (unbounded) or since < floor, or the buffer is
    # empty. Otherwise the buffer already fully answers the query.
    if floor is not None and since is not None and since >= floor:
        return in_memory[:limit]

    remaining = limit - len(in_memory)
    if remaining <= 0:
        return in_memory[:limit]

    persisted = await persistence.query_logs(
        app_name=app_name,
        min_level=min_level,
        before=floor,
        since=since,
        contains=contains,
        limit=remaining + len(in_memory),  # over-fetch to survive dedupe
    )

    seen = {(_iso(e.timestamp), e.logger_name, e.message) for e in in_memory}
    merged = list(in_memory)
    for row in persisted:
        key = (_iso(row.timestamp), row.logger_name, row.message)
        if key in seen:
            continue
        seen.add(key)
        merged.append(row)
        if len(merged) >= limit:
            break
    return merged[:limit]


async def merge_callback_history_with_history(
    in_memory: list[dict[str, Any]],
    *,
    app_name: str,
    callback_id: str,
    floor: dt.datetime | None,
    limit: int,
) -> list[dict[str, Any]]:
    """Merge in-memory callback-invocation dicts with persistent fall-through.

    ``in_memory`` is newest-first ``CallbackInvocation.to_dict()`` payloads.
    ``floor`` is the oldest in-memory record's timestamp; persisted rows older
    than it are appended. Returns at most ``limit`` dicts, newest-first.
    """
    persistence = get_history_persistence()
    if persistence is None:
        return in_memory[:limit]

    remaining = limit - len(in_memory)
    if remaining <= 0:
        return in_memory[:limit]

    persisted = await persistence.query_callback_history(
        app_name,
        callback_id,
        before=floor,
        limit=remaining + len(in_memory),
    )

    seen = {(d.get("timestamp"), d.get("callback_id"), d.get("outcome")) for d in in_memory}
    merged = list(in_memory)
    for d in persisted:
        key = (d.get("timestamp"), d.get("callback_id"), d.get("outcome"))
        if key in seen:
            continue
        seen.add(key)
        merged.append(d)
        if len(merged) >= limit:
            break
    return merged[:limit]


def _iso(value: object) -> str:
    if isinstance(value, dt.datetime):
        return value.isoformat()
    return str(value)


def _dumps(value: Any) -> str:  # noqa: ANN401 - serializes arbitrary to_dict payloads
    return meteorjson.dumps(value).decode("utf-8")


def _parse_ts(value: object) -> dt.datetime:
    try:
        return dt.datetime.fromisoformat(str(value))
    except (ValueError, TypeError):  # pragma: no cover - defensive
        return dt.datetime.now(tz=dt.UTC)


def _app_name_matches(entry_app_name: str | None, filter_name: str) -> bool:
    return entry_app_name == filter_name or (
        entry_app_name is not None and entry_app_name.endswith(f".{filter_name}")
    )
