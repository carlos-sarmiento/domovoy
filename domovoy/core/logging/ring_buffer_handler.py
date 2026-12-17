from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True)
class LogEntry:
    timestamp: datetime
    level: str
    level_no: int
    logger_name: str
    app_name: str | None
    message: str


class LogSubscriberQueue(asyncio.Queue[LogEntry]):
    def __init__(self, maxsize: int) -> None:
        super().__init__(maxsize=maxsize)
        self._dropped_count = 0

    @property
    def dropped_count(self) -> int:
        return self._dropped_count

    def record_drop(self) -> None:
        self._dropped_count += 1

    def consume_dropped_count(self) -> int:
        dropped = self._dropped_count
        self._dropped_count = 0
        return dropped


def _enqueue_or_drop(queue: LogSubscriberQueue, entry: LogEntry) -> None:
    try:
        queue.put_nowait(entry)
        return
    except asyncio.QueueFull:
        queue.record_drop()

    try:
        queue.get_nowait()
        queue.task_done()
    except asyncio.QueueEmpty:
        pass

    try:
        queue.put_nowait(entry)
    except asyncio.QueueFull:
        queue.record_drop()


class RingBufferHandler(logging.Handler):
    def __init__(self, maxlen: int = 5000, subscriber_queue_size: int = 1000) -> None:
        super().__init__()
        if subscriber_queue_size < 1:
            msg = f"subscriber_queue_size must be >= 1, got {subscriber_queue_size}"
            raise ValueError(msg)
        self._buffer: deque[LogEntry] = deque(maxlen=maxlen)
        self._lock_obj = threading.Lock()
        self._subscriber_queue_size = subscriber_queue_size
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, LogSubscriberQueue]] = []
        # Optional durable-history sink. Set by the engine when
        # history persistence is enabled; called synchronously on every emit with
        # the built LogEntry. The sink itself is cheap and non-raising (it only
        # enqueues to a write-behind buffer); we still guard the call so a buggy
        # sink can never break logging.
        self._history_sink: Callable[[LogEntry], None] | None = None

    def set_history_sink(self, sink: Callable[[LogEntry], None] | None) -> None:
        """Install (or clear) the durable-history sink."""
        with self._lock_obj:
            self._history_sink = sink

    def oldest_timestamp(self) -> datetime | None:
        """Return the timestamp of the oldest retained entry, or None if empty.

        This is the in-memory buffer "floor": a fall-through query whose ``since``
        predates this must consult persistent history to be complete.
        """
        with self._lock_obj:
            if not self._buffer:
                return None
            return self._buffer[0].timestamp

    def subscribe(self, *, maxsize: int | None = None) -> LogSubscriberQueue:
        """Register a new subscriber queue. Caller must be inside a running event loop."""
        loop = asyncio.get_running_loop()
        queue = LogSubscriberQueue(maxsize=maxsize or self._subscriber_queue_size)
        with self._lock_obj:
            self._subscribers.append((loop, queue))
        return queue

    def unsubscribe(self, queue: asyncio.Queue[LogEntry]) -> None:
        with self._lock_obj:
            self._subscribers = [(loop, q) for (loop, q) in self._subscribers if q is not queue]

    def subscriber_count(self) -> int:
        with self._lock_obj:
            return len(self._subscribers)

    def set_maxlen(self, maxlen: int) -> None:
        """Resize the buffer in place, preserving (up to ``maxlen``) recent entries.

        ``collections.deque.maxlen`` is read-only, so resizing requires building a new
        deque with the same contents. The existing handler instance is preserved so
        loggers that already added it via ``addHandler`` keep working.
        """
        if maxlen < 1:
            msg = f"maxlen must be >= 1, got {maxlen}"
            raise ValueError(msg)
        with self._lock_obj:
            self._buffer = deque(self._buffer, maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        # Wrap in try/except and delegate to handleError() on failure,
        # matching the stdlib handler contract.  Without this, an unexpected
        # exception (e.g. in call_soon_threadsafe or getMessage) would propagate
        # out of Logger.callHandlers into the *application* call site, turning a
        # diagnostics problem into an application crash.
        try:
            entry = LogEntry(
                timestamp=datetime.fromtimestamp(record.created, tz=UTC),
                level=record.levelname,
                level_no=record.levelno,
                logger_name=record.name,
                app_name=getattr(record, "app_name", None),
                message=record.getMessage(),
            )
            with self._lock_obj:
                self._buffer.append(entry)
                subs = list(self._subscribers)  # snapshot; release lock before scheduling
                history_sink = self._history_sink
            # Feed the durable-history sink (write-behind enqueue).
            # Guarded so a buggy sink can never break logging.
            if history_sink is not None:
                try:
                    history_sink(entry)
                except Exception:  # noqa: S110 - never let a sink break logging
                    pass
            dead: list[asyncio.Queue[LogEntry]] = []
            for loop, queue in subs:
                try:
                    loop.call_soon_threadsafe(_enqueue_or_drop, queue, entry)
                except RuntimeError:
                    # Loop may be closed (e.g. shutting down). Mark for reaping so we
                    # don't pay the overhead on every future emit.
                    dead.append(queue)
            if dead:
                with self._lock_obj:
                    self._subscribers = [(loop, q) for (loop, q) in self._subscribers if q not in dead]
        except Exception:
            self.handleError(record)

    def get_entries(
        self,
        *,
        app_name: str | None = None,
        min_level: int | None = None,
        limit: int = 100,
    ) -> list[LogEntry]:
        with self._lock_obj:
            entries = list(self._buffer)

        if app_name is not None:
            entries = [
                e
                for e in entries
                if e.app_name == app_name or (e.app_name is not None and e.app_name.endswith(f".{app_name}"))
            ]

        if min_level is not None:
            entries = [e for e in entries if e.level_no >= min_level]

        entries.reverse()
        return entries[:limit]
