from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from domovoy.core.logging.ring_buffer_handler import LogSubscriberQueue, RingBufferHandler
from domovoy.core.services.webapi.mcp.tools import McpTools


def _make_record(msg: str, level: int = logging.INFO, app_name: str | None = None) -> logging.LogRecord:
    record = logging.LogRecord(
        name="x", level=level, pathname="", lineno=0,
        msg=msg, args=(), exc_info=None,
    )
    if app_name is not None:
        record.app_name = app_name  # type: ignore[attr-defined]
    return record


def _make_tools_with_ready(
    handler: RingBufferHandler,
) -> tuple[McpTools, asyncio.Event]:
    """Return (tools, subscribed_event).

    ``subscribed_event`` is set the moment tail_logs() calls subscribe_logs(),
    so callers can await it instead of sleeping to avoid the startup race.
    """
    subscribed = asyncio.Event()
    original_subscribe = handler.subscribe

    def _notifying_subscribe(*, maxsize: int | None = None) -> LogSubscriberQueue:
        queue = original_subscribe(maxsize=maxsize)
        subscribed.set()
        return queue

    async def get_apps() -> dict[str, Any]:
        return {}

    tools = McpTools(
        get_all_apps_by_name=get_apps,
        get_log_entries=handler.get_entries,
        subscribe_logs=_notifying_subscribe,  # type: ignore[arg-type]
        unsubscribe_logs=handler.unsubscribe,
    )
    return tools, subscribed


def _make_tools(handler: RingBufferHandler) -> McpTools:
    async def get_apps() -> dict[str, Any]:
        return {}

    return McpTools(
        get_all_apps_by_name=get_apps,
        get_log_entries=handler.get_entries,
        subscribe_logs=handler.subscribe,
        unsubscribe_logs=handler.unsubscribe,
    )


async def test_tail_logs_yields_new_entries() -> None:
    handler = RingBufferHandler()
    tools, subscribed = _make_tools_with_ready(handler)

    received: list[dict[str, Any]] = []

    async def consume() -> None:
        async for entry in tools.tail_logs():
            received.append(entry)
            if len(received) >= 2:
                break

    task = asyncio.create_task(consume())
    await asyncio.wait_for(subscribed.wait(), timeout=1.0)

    handler.emit(_make_record("one"))
    handler.emit(_make_record("two"))

    await asyncio.wait_for(task, timeout=1.0)
    assert [r["message"] for r in received] == ["one", "two"]


async def test_tail_logs_filters_by_app_name() -> None:
    handler = RingBufferHandler()
    tools, subscribed = _make_tools_with_ready(handler)

    received: list[dict[str, Any]] = []

    async def consume() -> None:
        async for entry in tools.tail_logs(app_name="alpha"):
            received.append(entry)
            if received:
                break

    task = asyncio.create_task(consume())
    await asyncio.wait_for(subscribed.wait(), timeout=1.0)
    handler.emit(_make_record("ignore", app_name="beta"))
    handler.emit(_make_record("keep", app_name="alpha"))

    await asyncio.wait_for(task, timeout=1.0)
    assert [r["message"] for r in received] == ["keep"]


async def test_tail_logs_app_name_suffix_match() -> None:
    """Filter on `alpha` should match an entry with app_name `MyApp.alpha`, mirroring get_logs."""
    handler = RingBufferHandler()
    tools, subscribed = _make_tools_with_ready(handler)

    received: list[dict[str, Any]] = []

    async def consume() -> None:
        async for entry in tools.tail_logs(app_name="alpha"):
            received.append(entry)
            if received:
                break

    task = asyncio.create_task(consume())
    await asyncio.wait_for(subscribed.wait(), timeout=1.0)
    handler.emit(_make_record("ignore", app_name="OtherApp.beta"))
    handler.emit(_make_record("matched", app_name="MyApp.alpha"))

    await asyncio.wait_for(task, timeout=1.0)
    assert [r["message"] for r in received] == ["matched"]


async def test_tail_logs_filters_by_level_and_contains() -> None:
    handler = RingBufferHandler()
    tools, subscribed = _make_tools_with_ready(handler)

    received: list[dict[str, Any]] = []

    async def consume() -> None:
        async for entry in tools.tail_logs(level="WARNING", contains="boom"):
            received.append(entry)
            if received:
                break

    task = asyncio.create_task(consume())
    await asyncio.wait_for(subscribed.wait(), timeout=1.0)
    handler.emit(_make_record("INFO boom is too low", level=logging.INFO))
    handler.emit(_make_record("WARNING calm", level=logging.WARNING))
    handler.emit(_make_record("WARNING boom matches", level=logging.WARNING))

    await asyncio.wait_for(task, timeout=1.0)
    assert [r["message"] for r in received] == ["WARNING boom matches"]


async def test_tail_logs_unsubscribes_on_break() -> None:
    handler = RingBufferHandler()
    tools, subscribed = _make_tools_with_ready(handler)

    async def consume_one() -> None:
        async for _ in tools.tail_logs():
            return

    task = asyncio.create_task(consume_one())
    await asyncio.wait_for(subscribed.wait(), timeout=1.0)
    handler.emit(_make_record("first"))
    await asyncio.wait_for(task, timeout=1.0)
    # Yield once so the implicit aclose() of the async generator runs its finally.
    await asyncio.sleep(0)

    # After the generator's finally block runs, no subscribers should remain.
    assert handler.subscriber_count() == 0


async def test_tail_logs_unsubscribes_on_cancel() -> None:
    handler = RingBufferHandler()
    tools, subscribed = _make_tools_with_ready(handler)

    async def consume_forever() -> None:
        async for _ in tools.tail_logs():
            pass

    task = asyncio.create_task(consume_forever())
    await asyncio.wait_for(subscribed.wait(), timeout=1.0)
    assert handler.subscriber_count() == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)

    assert handler.subscriber_count() == 0


async def test_tail_logs_reports_dropped_entries_for_slow_consumer() -> None:
    handler = RingBufferHandler(subscriber_queue_size=1)
    tools, subscribed = _make_tools_with_ready(handler)

    async def consume_two() -> list[dict[str, Any]]:
        received: list[dict[str, Any]] = []
        async for entry in tools.tail_logs():
            received.append(entry)
            if len(received) >= 2:
                return received
        return received

    task = asyncio.create_task(consume_two())
    await asyncio.wait_for(subscribed.wait(), timeout=1.0)
    handler.emit(_make_record("one"))
    handler.emit(_make_record("two"))

    received = await asyncio.wait_for(task, timeout=1.0)
    assert received[0] == {"type": "dropped_log_entries", "dropped_count": 1}
    assert received[1]["message"] == "two"
    await asyncio.sleep(0)
    assert handler.subscriber_count() == 0


async def test_tail_logs_raises_when_subscribe_unconfigured() -> None:
    handler = RingBufferHandler()

    async def get_apps() -> dict[str, Any]:
        return {}

    tools = McpTools(get_all_apps_by_name=get_apps, get_log_entries=handler.get_entries)

    with pytest.raises(RuntimeError, match="subscribe_logs/unsubscribe_logs"):
        async for _ in tools.tail_logs():
            break
