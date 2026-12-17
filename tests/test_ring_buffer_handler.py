from __future__ import annotations

import asyncio
import logging
import threading

import pytest

from domovoy.core.logging import get_ring_buffer_handler
from domovoy.core.logging.ring_buffer_handler import RingBufferHandler


@pytest.fixture
def handler() -> RingBufferHandler:
    return RingBufferHandler(maxlen=100)


def test_set_maxlen_resizes_buffer_in_place() -> None:
    """The handler instance must be preserved (loggers added it via addHandler)."""
    handler = RingBufferHandler(maxlen=10)
    for i in range(15):
        _emit(handler, f"msg-{i}")
    # maxlen=10 means we kept the last 10 (msg-5 .. msg-14)
    assert len(handler.get_entries(limit=100)) == 10

    # Shrink to 3 — should keep the most recent 3.
    handler.set_maxlen(3)
    entries = handler.get_entries(limit=100)
    assert len(entries) == 3
    # get_entries reverses to newest-first
    assert [e.message for e in entries] == ["msg-14", "msg-13", "msg-12"]

    # Grow to 20 — current 3 entries preserved; new ones can fit alongside.
    handler.set_maxlen(20)
    for i in range(15, 25):
        _emit(handler, f"msg-{i}")
    entries = handler.get_entries(limit=100)
    assert len(entries) == 13  # 3 retained + 10 new
    assert entries[0].message == "msg-24"


def test_set_maxlen_rejects_zero_or_negative() -> None:
    handler = RingBufferHandler()
    with pytest.raises(ValueError, match="maxlen must be >= 1"):
        handler.set_maxlen(0)
    with pytest.raises(ValueError, match="maxlen must be >= 1"):
        handler.set_maxlen(-5)


def test_subscriber_queue_size_rejects_zero_or_negative() -> None:
    with pytest.raises(ValueError, match="subscriber_queue_size must be >= 1"):
        RingBufferHandler(subscriber_queue_size=0)


def test_module_level_handler_factory_default_is_debug() -> None:
    """The singleton ring buffer's factory default is DEBUG.

    TRACE is too noisy to capture by default (hundreds of records per startup
    with a small workload). Operators who want TRACE in the buffer set
    `webapi.mcp.log_level: trace` in config, which the runtime applies in
    DomovoyWebApi.start. The original bug this regression-tests against is
    SILENT dropping with no opt-in path — that's now fixed by the explicit
    McpConfig.log_level field documented in CLAUDE.md.
    """
    assert get_ring_buffer_handler().level == logging.DEBUG, (
        "Module-level ring buffer factory default must be DEBUG (10); "
        f"got level={get_ring_buffer_handler().level}. To capture TRACE, "
        "set webapi.mcp.log_level: trace in config — the runtime overrides "
        "this in DomovoyWebApi.start. See domovoy/core/logging/__init__.py "
        "and domovoy/core/services/webapi/__init__.py."
    )


def _emit(handler: RingBufferHandler, message: str, *, app_name: str | None = None) -> None:
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg=message,
        args=(),
        exc_info=None,
    )
    if app_name is not None:
        record.app_name = app_name  # type: ignore[attr-defined]
    handler.emit(record)


class TestAppNameFiltering:
    def test_exact_match(self, handler: RingBufferHandler) -> None:
        _emit(handler, "msg", app_name="PackageTracker.package_tracker")
        entries = handler.get_entries(app_name="PackageTracker.package_tracker")
        assert len(entries) == 1

    def test_suffix_match(self, handler: RingBufferHandler) -> None:
        _emit(handler, "msg", app_name="PackageTracker.package_tracker")
        entries = handler.get_entries(app_name="package_tracker")
        assert len(entries) == 1

    def test_no_match(self, handler: RingBufferHandler) -> None:
        _emit(handler, "msg", app_name="PackageTracker.package_tracker")
        entries = handler.get_entries(app_name="other_app")
        assert len(entries) == 0

    def test_no_filter_returns_all(self, handler: RingBufferHandler) -> None:
        _emit(handler, "msg1", app_name="App.one")
        _emit(handler, "msg2", app_name="App.two")
        _emit(handler, "msg3")
        entries = handler.get_entries()
        assert len(entries) == 3

    def test_suffix_does_not_match_partial(self, handler: RingBufferHandler) -> None:
        """Filtering by 'tracker' should NOT match 'PackageTracker.package_tracker'."""
        _emit(handler, "msg", app_name="PackageTracker.package_tracker")
        entries = handler.get_entries(app_name="tracker")
        assert len(entries) == 0

    def test_entries_without_app_name_excluded(self, handler: RingBufferHandler) -> None:
        _emit(handler, "msg1", app_name="App.my_app")
        _emit(handler, "msg2")  # no app_name
        entries = handler.get_entries(app_name="my_app")
        assert len(entries) == 1
        assert entries[0].message == "msg1"


async def test_subscribe_receives_new_entries() -> None:
    handler = RingBufferHandler()
    queue = handler.subscribe()
    try:
        record = logging.LogRecord(
            name="x", level=logging.INFO, pathname="", lineno=0,
            msg="hello", args=(), exc_info=None,
        )
        handler.emit(record)
        entry = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert entry.message == "hello"
    finally:
        handler.unsubscribe(queue)


async def test_unsubscribe_stops_delivery() -> None:
    handler = RingBufferHandler()
    queue = handler.subscribe()
    handler.unsubscribe(queue)

    record = logging.LogRecord(
        name="x", level=logging.INFO, pathname="", lineno=0,
        msg="post-unsub", args=(), exc_info=None,
    )
    handler.emit(record)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(queue.get(), timeout=0.1)


async def test_emit_from_other_thread_reaches_subscriber() -> None:
    handler = RingBufferHandler()
    queue = handler.subscribe()
    try:
        def emit_from_thread() -> None:
            record = logging.LogRecord(
                name="x", level=logging.INFO, pathname="", lineno=0,
                msg="cross-thread", args=(), exc_info=None,
            )
            handler.emit(record)

        threading.Thread(target=emit_from_thread).start()
        entry = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert entry.message == "cross-thread"
    finally:
        handler.unsubscribe(queue)


async def test_emit_reaps_subscribers_with_closed_loops() -> None:
    """When call_soon_threadsafe raises RuntimeError (closed loop), the subscriber is removed."""
    handler = RingBufferHandler()
    handler.subscribe()  # one subscriber whose loop will appear closed
    live_queue = handler.subscribe()

    # Replace the first subscriber's loop with one that raises RuntimeError on schedule.
    class _ClosedLoopStub:
        def call_soon_threadsafe(self, *_args: object, **_kwargs: object) -> None:
            msg = "Event loop is closed"
            raise RuntimeError(msg)

    with handler._lock_obj:
        _, q0 = handler._subscribers[0]
        handler._subscribers[0] = (_ClosedLoopStub(), q0)  # type: ignore[list-item]

    assert handler.subscriber_count() == 2

    record = logging.LogRecord(
        name="x", level=logging.INFO, pathname="", lineno=0,
        msg="reap", args=(), exc_info=None,
    )
    handler.emit(record)

    # Live subscriber still receives the entry.
    entry = await asyncio.wait_for(live_queue.get(), timeout=1.0)
    assert entry.message == "reap"

    # Dead subscriber has been reaped.
    assert handler.subscriber_count() == 1
    handler.unsubscribe(live_queue)


async def test_subscriber_queue_is_bounded_and_tracks_drops() -> None:
    handler = RingBufferHandler(subscriber_queue_size=1)
    queue = handler.subscribe()
    try:
        _emit(handler, "one")
        _emit(handler, "two")
        await asyncio.sleep(0)

        assert queue.dropped_count == 1
        entry = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert entry.message == "two"
        assert queue.consume_dropped_count() == 1
        assert queue.consume_dropped_count() == 0
    finally:
        handler.unsubscribe(queue)
