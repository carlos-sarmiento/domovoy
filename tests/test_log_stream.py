"""Tests for GET /logs/stream (Server-Sent Events).

Tests verify:
  - Stream delivers new log entries as SSE ``data:`` frames
  - Filters (app_name, level, contains) work correctly including suffix-match
  - Auth is required by default (bearer header + ?token= fallback)
  - Slow-client drop: bounded queue drops old entries and emits a drop notice
  - Disconnect cleanup: subscriber is unsubscribed when the client disconnects
  - Ring-buffer bounds are respected (reuses existing subscriber machinery)
  - Invalid level query param returns 400
  - Keepalive comments are emitted when no entries arrive
  - Disabled endpoint is not mounted
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase, TestClient

from domovoy.core.logging.ring_buffer_handler import LogEntry, LogSubscriberQueue, RingBufferHandler
from domovoy.core.services.webapi import build_webapi_application
from domovoy.core.services.webapi.log_stream import (
    LOG_STREAM_PATH,
    _drop_notice,
    _entry_matches,
    _keepalive,
    _serialize_entry,
    check_sse_auth,
    make_log_stream_handler,
)
from domovoy.core.services.service import DomovoyServiceResources


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_record(
    msg: str,
    level: int = logging.INFO,
    app_name: str | None = None,
) -> logging.LogRecord:
    record = logging.LogRecord(
        name="test",
        level=level,
        pathname="",
        lineno=0,
        msg=msg,
        args=(),
        exc_info=None,
    )
    if app_name is not None:
        record.app_name = app_name  # type: ignore[attr-defined]
    return record


def _make_resources() -> DomovoyServiceResources:
    return DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
        get_engine_info=lambda: (0.0, None),
    )


def _make_app(
    *,
    enabled: bool = True,
    auth_required: bool = False,
    auth_token: str | None = None,
    ring_buffer: RingBufferHandler | None = None,
    subscriber_queue_size: int = 100,
    keepalive_interval: float = 0.0,
) -> web.Application:
    """Build a minimal aiohttp app with only the log-stream endpoint."""
    resources = _make_resources()

    mock_config = MagicMock()
    mock_config.graphql.enabled = False
    mock_config.webhooks.enabled = False
    mock_config.mcp.enabled = False
    mock_config.cors_allowed_origins = []
    mock_config.log_stream.enabled = enabled
    mock_config.log_stream.auth_required = auth_required
    mock_config.log_stream.auth_token = auth_token
    mock_config.log_stream.subscriber_queue_size = subscriber_queue_size
    mock_config.log_stream.keepalive_interval = keepalive_interval
    mock_config.auth_token = auth_token
    # Needed by validate() which is called inside build_webapi_application
    mock_config.validate = MagicMock()

    _buffer = ring_buffer or RingBufferHandler()

    with patch("domovoy.core.services.webapi.get_ring_buffer_handler", return_value=_buffer):
        return build_webapi_application(resources, mock_config)


# ---------------------------------------------------------------------------
# Unit tests for helpers
# ---------------------------------------------------------------------------


def test_serialize_entry_format() -> None:
    """_serialize_entry returns valid SSE data frame."""
    from datetime import UTC, datetime

    entry = LogEntry(
        timestamp=datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC),
        level="INFO",
        level_no=logging.INFO,
        logger_name="domovoy.apps.my_app",
        app_name="my_app",
        message="hello world",
    )
    raw = _serialize_entry(entry)
    assert raw.startswith(b"data: ")
    assert raw.endswith(b"\n\n")
    payload = json.loads(raw[len(b"data: ") :].strip())
    assert payload["message"] == "hello world"
    assert payload["level"] == "INFO"
    assert payload["app_name"] == "my_app"
    assert "timestamp" in payload


def test_drop_notice_format() -> None:
    """_drop_notice returns valid SSE event: dropped frame."""
    raw = _drop_notice(3)
    assert b"event: dropped" in raw
    assert b"data: " in raw
    assert raw.endswith(b"\n\n")
    data_line = next(line for line in raw.split(b"\n") if line.startswith(b"data:"))
    payload = json.loads(data_line[len(b"data: ") :])
    assert payload["type"] == "dropped_log_entries"
    assert payload["dropped_count"] == 3


def test_keepalive_format() -> None:
    """_keepalive returns a valid SSE comment."""
    raw = _keepalive()
    assert raw.startswith(b":")
    assert raw.endswith(b"\n\n")


def test_entry_matches_no_filters() -> None:
    """Entry matches when no filters are set."""
    from datetime import UTC, datetime

    entry = LogEntry(
        timestamp=datetime(2024, 1, 1, tzinfo=UTC),
        level="INFO",
        level_no=logging.INFO,
        logger_name="x",
        app_name="app1",
        message="test",
    )
    assert _entry_matches(entry, app_name_filter=None, min_level=None, needle=None)


def test_entry_matches_app_name_exact() -> None:
    """Entry matches on exact app_name."""
    from datetime import UTC, datetime

    entry = LogEntry(
        timestamp=datetime(2024, 1, 1, tzinfo=UTC),
        level="INFO",
        level_no=logging.INFO,
        logger_name="x",
        app_name="my_app",
        message="msg",
    )
    assert _entry_matches(entry, app_name_filter="my_app", min_level=None, needle=None)
    assert not _entry_matches(entry, app_name_filter="other_app", min_level=None, needle=None)


def test_entry_matches_app_name_suffix() -> None:
    """Entry matches on app_name suffix (e.g. MyApp.my_app)."""
    from datetime import UTC, datetime

    entry = LogEntry(
        timestamp=datetime(2024, 1, 1, tzinfo=UTC),
        level="INFO",
        level_no=logging.INFO,
        logger_name="x",
        app_name="MyApp.my_app",
        message="msg",
    )
    assert _entry_matches(entry, app_name_filter="my_app", min_level=None, needle=None)
    assert not _entry_matches(entry, app_name_filter="app", min_level=None, needle=None)


def test_entry_matches_level() -> None:
    """Entry matches min_level filter."""
    from datetime import UTC, datetime

    entry = LogEntry(
        timestamp=datetime(2024, 1, 1, tzinfo=UTC),
        level="DEBUG",
        level_no=logging.DEBUG,
        logger_name="x",
        app_name=None,
        message="debug msg",
    )
    assert _entry_matches(entry, app_name_filter=None, min_level=logging.DEBUG, needle=None)
    assert not _entry_matches(entry, app_name_filter=None, min_level=logging.WARNING, needle=None)


def test_entry_matches_contains() -> None:
    """Entry matches contains filter (case-insensitive)."""
    from datetime import UTC, datetime

    entry = LogEntry(
        timestamp=datetime(2024, 1, 1, tzinfo=UTC),
        level="INFO",
        level_no=logging.INFO,
        logger_name="x",
        app_name=None,
        message="Hello WORLD",
    )
    assert _entry_matches(entry, app_name_filter=None, min_level=None, needle="hello")
    assert _entry_matches(entry, app_name_filter=None, min_level=None, needle="world")
    assert not _entry_matches(entry, app_name_filter=None, min_level=None, needle="xyz")


# ---------------------------------------------------------------------------
# check_sse_auth unit tests
# ---------------------------------------------------------------------------


def _fake_request(
    *,
    auth_header: str | None = None,
    token_param: str | None = None,
) -> MagicMock:
    request = MagicMock(spec=web.Request)
    headers: dict[str, str] = {}
    if auth_header is not None:
        headers["Authorization"] = auth_header
    request.headers = headers

    query: dict[str, str] = {}
    if token_param is not None:
        query["token"] = token_param
    url_mock = MagicMock()
    url_mock.query = query
    request.rel_url = url_mock
    return request


def test_check_sse_auth_not_required() -> None:
    """Auth passes when not required regardless of credentials."""
    request = _fake_request()
    result = check_sse_auth(request, expected_token="secret", auth_required=False)
    assert result is None


def test_check_sse_auth_bearer_header_valid() -> None:
    """Auth passes with correct Bearer header."""
    request = _fake_request(auth_header="Bearer my-token")
    result = check_sse_auth(request, expected_token="my-token", auth_required=True)
    assert result is None


def test_check_sse_auth_bearer_header_invalid() -> None:
    """Auth fails with wrong Bearer header."""
    request = _fake_request(auth_header="Bearer wrong-token")
    result = check_sse_auth(request, expected_token="my-token", auth_required=True)
    assert result is not None
    assert result.status == 401


def test_check_sse_auth_token_query_param() -> None:
    """Auth passes with ?token= query parameter."""
    request = _fake_request(token_param="my-token")
    result = check_sse_auth(request, expected_token="my-token", auth_required=True)
    assert result is None


def test_check_sse_auth_token_query_param_invalid() -> None:
    """Auth fails with wrong ?token= query parameter."""
    request = _fake_request(token_param="wrong")
    result = check_sse_auth(request, expected_token="my-token", auth_required=True)
    assert result is not None
    assert result.status == 401


def test_check_sse_auth_missing_credentials() -> None:
    """Auth fails when no credentials provided."""
    request = _fake_request()
    result = check_sse_auth(request, expected_token="my-token", auth_required=True)
    assert result is not None
    assert result.status == 401


def test_check_sse_auth_no_expected_token() -> None:
    """Auth fails (403) when auth required but no token configured."""
    request = _fake_request(auth_header="Bearer something")
    result = check_sse_auth(request, expected_token=None, auth_required=True)
    assert result is not None
    assert result.status == 403


# ---------------------------------------------------------------------------
# Integration tests via make_log_stream_handler
# ---------------------------------------------------------------------------


async def _collect_from_handler(
    handler: Any,
    ring_buffer: RingBufferHandler,
    *,
    emit_records: list[logging.LogRecord],
    max_entries: int,
    request_kwargs: dict[str, Any] | None = None,
) -> list[bytes]:
    """Run the SSE handler against a fake request and collect written chunks.

    Emits `emit_records` into the ring buffer after the subscriber is registered,
    then waits for `max_entries` writes before cancelling the handler task.
    """
    written: list[bytes] = []
    subscribed = asyncio.Event()

    # Intercept subscribe() so we know when to start emitting.
    original_subscribe = ring_buffer.subscribe

    def _notifying_subscribe(*, maxsize: int | None = None) -> LogSubscriberQueue:
        q = original_subscribe(maxsize=maxsize)
        subscribed.set()
        return q

    # Build a fake StreamResponse
    stream_response = MagicMock(spec=web.StreamResponse)
    prepared = asyncio.Event()

    async def fake_prepare(_req: Any) -> None:
        prepared.set()

    async def fake_write(data: bytes) -> None:
        written.append(data)

    stream_response.prepare = fake_prepare
    stream_response.write = fake_write

    # Build a fake request
    request = MagicMock(spec=web.Request)
    headers: dict[str, str] = {}
    request.headers = headers
    url_mock = MagicMock()
    url_mock.query = request_kwargs or {}
    request.rel_url = url_mock

    # Patch subscribe
    ring_buffer.subscribe = _notifying_subscribe  # type: ignore[method-assign]

    # Patch web.StreamResponse to return our fake
    with patch("domovoy.core.services.webapi.log_stream.web.StreamResponse", return_value=stream_response):
        task = asyncio.create_task(handler(request))
        # Wait for the handler to subscribe and prepare the response
        await asyncio.wait_for(subscribed.wait(), timeout=1.0)

        for record in emit_records:
            ring_buffer.emit(record)

        # Wait until we have max_entries or timeout
        deadline = asyncio.get_event_loop().time() + 1.0
        while len(written) < max_entries and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.01)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    return written


async def test_handler_delivers_entries() -> None:
    """Handler writes SSE data frames for each matching log entry."""
    ring_buffer = RingBufferHandler()
    written: list[bytes] = []
    subscribed = asyncio.Event()

    original_subscribe = ring_buffer.subscribe

    def _notifying_sub(*, maxsize: int | None = None) -> LogSubscriberQueue:
        q = original_subscribe(maxsize=maxsize)
        subscribed.set()
        return q

    ring_buffer.subscribe = _notifying_sub  # type: ignore[method-assign]

    handler = make_log_stream_handler(
        ring_buffer,
        expected_token=None,
        auth_required=False,
        subscriber_queue_size=100,
        keepalive_interval=0.0,
    )

    stream_response = MagicMock(spec=web.StreamResponse)
    stream_response.prepare = AsyncMock()
    stream_response.write = AsyncMock(side_effect=lambda data: written.append(data))

    request = MagicMock(spec=web.Request)
    request.headers = {}
    url_mock = MagicMock()
    url_mock.query = {}
    request.rel_url = url_mock

    with patch("domovoy.core.services.webapi.log_stream.web.StreamResponse", return_value=stream_response):
        task = asyncio.create_task(handler(request))
        await asyncio.wait_for(subscribed.wait(), timeout=1.0)

        ring_buffer.emit(_make_record("msg-one", logging.INFO))
        ring_buffer.emit(_make_record("msg-two", logging.INFO))

        deadline = asyncio.get_event_loop().time() + 1.0
        while len(written) < 2 and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.01)

        task.cancel()
        await asyncio.wait([task], timeout=1.0)  # handler catches CancelledError and exits cleanly

    assert len(written) >= 2
    messages = []
    for chunk in written:
        if chunk.startswith(b"data: "):
            payload = json.loads(chunk[len(b"data: ") :].strip())
            messages.append(payload["message"])
    assert "msg-one" in messages
    assert "msg-two" in messages


async def test_handler_filters_by_app_name() -> None:
    """Only entries matching the app_name filter are sent."""
    ring_buffer = RingBufferHandler()
    subscribed = asyncio.Event()
    original_subscribe = ring_buffer.subscribe

    def _notifying_sub(*, maxsize: int | None = None) -> LogSubscriberQueue:
        q = original_subscribe(maxsize=maxsize)
        subscribed.set()
        return q

    ring_buffer.subscribe = _notifying_sub  # type: ignore[method-assign]

    handler = make_log_stream_handler(
        ring_buffer,
        expected_token=None,
        auth_required=False,
        subscriber_queue_size=100,
        keepalive_interval=0.0,
    )

    written: list[bytes] = []
    stream_response = MagicMock(spec=web.StreamResponse)
    stream_response.prepare = AsyncMock()
    stream_response.write = AsyncMock(side_effect=lambda data: written.append(data))

    request = MagicMock(spec=web.Request)
    request.headers = {}
    url_mock = MagicMock()
    url_mock.query = {"app_name": "target_app"}
    request.rel_url = url_mock

    with patch("domovoy.core.services.webapi.log_stream.web.StreamResponse", return_value=stream_response):
        task = asyncio.create_task(handler(request))
        await asyncio.wait_for(subscribed.wait(), timeout=1.0)

        ring_buffer.emit(_make_record("from other", logging.INFO, app_name="other_app"))
        ring_buffer.emit(_make_record("from target", logging.INFO, app_name="target_app"))

        deadline = asyncio.get_event_loop().time() + 1.0
        while len(written) < 1 and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.01)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    data_chunks = [chunk for chunk in written if chunk.startswith(b"data: ")]
    messages = [json.loads(c[len(b"data: ") :].strip())["message"] for c in data_chunks]
    assert messages == ["from target"]


async def test_handler_filters_by_level() -> None:
    """Only entries at or above the requested level are sent."""
    ring_buffer = RingBufferHandler()
    subscribed = asyncio.Event()
    original_subscribe = ring_buffer.subscribe

    def _notifying_sub(*, maxsize: int | None = None) -> LogSubscriberQueue:
        q = original_subscribe(maxsize=maxsize)
        subscribed.set()
        return q

    ring_buffer.subscribe = _notifying_sub  # type: ignore[method-assign]

    handler = make_log_stream_handler(
        ring_buffer,
        expected_token=None,
        auth_required=False,
        subscriber_queue_size=100,
        keepalive_interval=0.0,
    )

    written: list[bytes] = []
    stream_response = MagicMock(spec=web.StreamResponse)
    stream_response.prepare = AsyncMock()
    stream_response.write = AsyncMock(side_effect=lambda data: written.append(data))

    request = MagicMock(spec=web.Request)
    request.headers = {}
    url_mock = MagicMock()
    url_mock.query = {"level": "WARNING"}
    request.rel_url = url_mock

    with patch("domovoy.core.services.webapi.log_stream.web.StreamResponse", return_value=stream_response):
        task = asyncio.create_task(handler(request))
        await asyncio.wait_for(subscribed.wait(), timeout=1.0)

        ring_buffer.emit(_make_record("debug msg", logging.DEBUG))
        ring_buffer.emit(_make_record("info msg", logging.INFO))
        ring_buffer.emit(_make_record("warning msg", logging.WARNING))
        ring_buffer.emit(_make_record("error msg", logging.ERROR))

        deadline = asyncio.get_event_loop().time() + 1.0
        while len(written) < 2 and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.01)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    data_chunks = [chunk for chunk in written if chunk.startswith(b"data: ")]
    messages = [json.loads(c[len(b"data: ") :].strip())["message"] for c in data_chunks]
    assert "debug msg" not in messages
    assert "info msg" not in messages
    assert "warning msg" in messages
    assert "error msg" in messages


async def test_handler_filters_by_contains() -> None:
    """Only entries matching the contains filter are sent."""
    ring_buffer = RingBufferHandler()
    subscribed = asyncio.Event()
    original_subscribe = ring_buffer.subscribe

    def _notifying_sub(*, maxsize: int | None = None) -> LogSubscriberQueue:
        q = original_subscribe(maxsize=maxsize)
        subscribed.set()
        return q

    ring_buffer.subscribe = _notifying_sub  # type: ignore[method-assign]

    handler = make_log_stream_handler(
        ring_buffer,
        expected_token=None,
        auth_required=False,
        subscriber_queue_size=100,
        keepalive_interval=0.0,
    )

    written: list[bytes] = []
    stream_response = MagicMock(spec=web.StreamResponse)
    stream_response.prepare = AsyncMock()
    stream_response.write = AsyncMock(side_effect=lambda data: written.append(data))

    request = MagicMock(spec=web.Request)
    request.headers = {}
    url_mock = MagicMock()
    url_mock.query = {"contains": "BOOM"}  # case-insensitive
    request.rel_url = url_mock

    with patch("domovoy.core.services.webapi.log_stream.web.StreamResponse", return_value=stream_response):
        task = asyncio.create_task(handler(request))
        await asyncio.wait_for(subscribed.wait(), timeout=1.0)

        ring_buffer.emit(_make_record("all quiet", logging.INFO))
        ring_buffer.emit(_make_record("boom goes the dynamite", logging.INFO))

        deadline = asyncio.get_event_loop().time() + 1.0
        while len(written) < 1 and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.01)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    data_chunks = [chunk for chunk in written if chunk.startswith(b"data: ")]
    messages = [json.loads(c[len(b"data: ") :].strip())["message"] for c in data_chunks]
    assert messages == ["boom goes the dynamite"]


async def test_handler_app_name_suffix_match() -> None:
    """app_name filter uses suffix matching (MyApp.my_app matches my_app)."""
    ring_buffer = RingBufferHandler()
    subscribed = asyncio.Event()
    original_subscribe = ring_buffer.subscribe

    def _notifying_sub(*, maxsize: int | None = None) -> LogSubscriberQueue:
        q = original_subscribe(maxsize=maxsize)
        subscribed.set()
        return q

    ring_buffer.subscribe = _notifying_sub  # type: ignore[method-assign]

    handler = make_log_stream_handler(
        ring_buffer,
        expected_token=None,
        auth_required=False,
        subscriber_queue_size=100,
        keepalive_interval=0.0,
    )

    written: list[bytes] = []
    stream_response = MagicMock(spec=web.StreamResponse)
    stream_response.prepare = AsyncMock()
    stream_response.write = AsyncMock(side_effect=lambda data: written.append(data))

    request = MagicMock(spec=web.Request)
    request.headers = {}
    url_mock = MagicMock()
    url_mock.query = {"app_name": "my_app"}
    request.rel_url = url_mock

    with patch("domovoy.core.services.webapi.log_stream.web.StreamResponse", return_value=stream_response):
        task = asyncio.create_task(handler(request))
        await asyncio.wait_for(subscribed.wait(), timeout=1.0)

        ring_buffer.emit(_make_record("suffix match", logging.INFO, app_name="MyApp.my_app"))

        deadline = asyncio.get_event_loop().time() + 1.0
        while len(written) < 1 and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.01)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    data_chunks = [chunk for chunk in written if chunk.startswith(b"data: ")]
    messages = [json.loads(c[len(b"data: ") :].strip())["message"] for c in data_chunks]
    assert messages == ["suffix match"]


async def test_handler_unsubscribes_on_disconnect() -> None:
    """Subscriber is cleaned up when the client disconnects (write error)."""
    ring_buffer = RingBufferHandler()
    subscribed = asyncio.Event()
    original_subscribe = ring_buffer.subscribe

    def _notifying_sub(*, maxsize: int | None = None) -> LogSubscriberQueue:
        q = original_subscribe(maxsize=maxsize)
        subscribed.set()
        return q

    ring_buffer.subscribe = _notifying_sub  # type: ignore[method-assign]

    handler = make_log_stream_handler(
        ring_buffer,
        expected_token=None,
        auth_required=False,
        subscriber_queue_size=100,
        keepalive_interval=0.0,
    )

    # Simulate a write error (client disconnected)
    write_count = 0

    async def fake_write(data: bytes) -> None:
        nonlocal write_count
        write_count += 1
        if write_count >= 1:
            raise ConnectionResetError("client gone")

    stream_response = MagicMock(spec=web.StreamResponse)
    stream_response.prepare = AsyncMock()
    stream_response.write = fake_write

    request = MagicMock(spec=web.Request)
    request.headers = {}
    url_mock = MagicMock()
    url_mock.query = {}
    request.rel_url = url_mock

    with patch("domovoy.core.services.webapi.log_stream.web.StreamResponse", return_value=stream_response):
        task = asyncio.create_task(handler(request))
        await asyncio.wait_for(subscribed.wait(), timeout=1.0)
        assert ring_buffer.subscriber_count() == 1

        ring_buffer.emit(_make_record("trigger disconnect"))
        await asyncio.wait_for(task, timeout=1.0)

    # After disconnect, subscriber must be cleaned up
    assert ring_buffer.subscriber_count() == 0


async def test_handler_slow_client_drop_notice() -> None:
    """Slow client gets a drop notice (event: dropped) frame."""
    ring_buffer = RingBufferHandler(subscriber_queue_size=1)
    subscribed = asyncio.Event()
    original_subscribe = ring_buffer.subscribe

    def _notifying_sub(*, maxsize: int | None = None) -> LogSubscriberQueue:
        q = original_subscribe(maxsize=maxsize)
        subscribed.set()
        return q

    ring_buffer.subscribe = _notifying_sub  # type: ignore[method-assign]

    handler = make_log_stream_handler(
        ring_buffer,
        expected_token=None,
        auth_required=False,
        subscriber_queue_size=1,  # tiny queue to force drops
        keepalive_interval=0.0,
    )

    written: list[bytes] = []
    stream_response = MagicMock(spec=web.StreamResponse)
    stream_response.prepare = AsyncMock()
    stream_response.write = AsyncMock(side_effect=lambda data: written.append(data))

    request = MagicMock(spec=web.Request)
    request.headers = {}
    url_mock = MagicMock()
    url_mock.query = {}
    request.rel_url = url_mock

    with patch("domovoy.core.services.webapi.log_stream.web.StreamResponse", return_value=stream_response):
        task = asyncio.create_task(handler(request))
        await asyncio.wait_for(subscribed.wait(), timeout=1.0)

        # Emit 2 entries into a queue of size 1 so one gets dropped
        ring_buffer.emit(_make_record("first"))
        ring_buffer.emit(_make_record("second"))

        # Wait for at least 2 writes (drop notice + second entry)
        deadline = asyncio.get_event_loop().time() + 1.0
        while len(written) < 2 and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.01)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    # At least one chunk should be an event: dropped frame
    drop_chunks = [c for c in written if b"event: dropped" in c]
    assert len(drop_chunks) >= 1, f"Expected drop notice; got chunks: {written}"


async def test_handler_unsubscribes_on_cancel() -> None:
    """Subscriber is cleaned up when the handler task is cancelled."""
    ring_buffer = RingBufferHandler()
    subscribed = asyncio.Event()
    original_subscribe = ring_buffer.subscribe

    def _notifying_sub(*, maxsize: int | None = None) -> LogSubscriberQueue:
        q = original_subscribe(maxsize=maxsize)
        subscribed.set()
        return q

    ring_buffer.subscribe = _notifying_sub  # type: ignore[method-assign]

    handler = make_log_stream_handler(
        ring_buffer,
        expected_token=None,
        auth_required=False,
        subscriber_queue_size=100,
        keepalive_interval=0.0,
    )

    stream_response = MagicMock(spec=web.StreamResponse)
    stream_response.prepare = AsyncMock()

    # write blocks forever (simulates idle connection)
    async def _blocking_write(_data: bytes) -> None:
        await asyncio.sleep(1000)

    stream_response.write = _blocking_write

    request = MagicMock(spec=web.Request)
    request.headers = {}
    url_mock = MagicMock()
    url_mock.query = {}
    request.rel_url = url_mock

    with patch("domovoy.core.services.webapi.log_stream.web.StreamResponse", return_value=stream_response):
        task = asyncio.create_task(handler(request))
        await asyncio.wait_for(subscribed.wait(), timeout=1.0)
        assert ring_buffer.subscriber_count() == 1

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)  # let the finally block run

    assert ring_buffer.subscriber_count() == 0


async def test_handler_invalid_level_returns_400() -> None:
    """A request with an unrecognised ?level= value returns 400 before subscribing."""
    ring_buffer = RingBufferHandler()

    handler = make_log_stream_handler(
        ring_buffer,
        expected_token=None,
        auth_required=False,
        subscriber_queue_size=100,
        keepalive_interval=0.0,
    )

    request = MagicMock(spec=web.Request)
    request.headers = {}
    url_mock = MagicMock()
    url_mock.query = {"level": "BOGUS"}
    request.rel_url = url_mock

    response = await handler(request)
    assert response.status == 400
    assert ring_buffer.subscriber_count() == 0


async def test_handler_auth_required_no_credentials() -> None:
    """Auth-required handler returns 401 when no credentials given."""
    ring_buffer = RingBufferHandler()

    handler = make_log_stream_handler(
        ring_buffer,
        expected_token="secret",
        auth_required=True,
        subscriber_queue_size=100,
        keepalive_interval=0.0,
    )

    request = MagicMock(spec=web.Request)
    request.headers = {}
    url_mock = MagicMock()
    url_mock.query = {}
    request.rel_url = url_mock

    response = await handler(request)
    assert response.status == 401
    assert ring_buffer.subscriber_count() == 0


async def test_handler_auth_bearer_header() -> None:
    """Auth-required handler accepts correct Bearer header."""
    ring_buffer = RingBufferHandler()
    subscribed = asyncio.Event()
    original_subscribe = ring_buffer.subscribe

    def _notifying_sub(*, maxsize: int | None = None) -> LogSubscriberQueue:
        q = original_subscribe(maxsize=maxsize)
        subscribed.set()
        return q

    ring_buffer.subscribe = _notifying_sub  # type: ignore[method-assign]

    handler = make_log_stream_handler(
        ring_buffer,
        expected_token="my-secret",
        auth_required=True,
        subscriber_queue_size=100,
        keepalive_interval=0.0,
    )

    stream_response = MagicMock(spec=web.StreamResponse)
    stream_response.prepare = AsyncMock()
    stream_response.write = AsyncMock()

    request = MagicMock(spec=web.Request)
    request.headers = {"Authorization": "Bearer my-secret"}
    url_mock = MagicMock()
    url_mock.query = {}
    request.rel_url = url_mock

    with patch("domovoy.core.services.webapi.log_stream.web.StreamResponse", return_value=stream_response):
        task = asyncio.create_task(handler(request))
        await asyncio.wait_for(subscribed.wait(), timeout=1.0)
        assert ring_buffer.subscriber_count() == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_handler_auth_query_param_fallback() -> None:
    """Auth-required handler accepts ?token= query parameter."""
    ring_buffer = RingBufferHandler()
    subscribed = asyncio.Event()
    original_subscribe = ring_buffer.subscribe

    def _notifying_sub(*, maxsize: int | None = None) -> LogSubscriberQueue:
        q = original_subscribe(maxsize=maxsize)
        subscribed.set()
        return q

    ring_buffer.subscribe = _notifying_sub  # type: ignore[method-assign]

    handler = make_log_stream_handler(
        ring_buffer,
        expected_token="my-secret",
        auth_required=True,
        subscriber_queue_size=100,
        keepalive_interval=0.0,
    )

    stream_response = MagicMock(spec=web.StreamResponse)
    stream_response.prepare = AsyncMock()
    stream_response.write = AsyncMock()

    request = MagicMock(spec=web.Request)
    request.headers = {}
    url_mock = MagicMock()
    url_mock.query = {"token": "my-secret"}
    request.rel_url = url_mock

    with patch("domovoy.core.services.webapi.log_stream.web.StreamResponse", return_value=stream_response):
        task = asyncio.create_task(handler(request))
        await asyncio.wait_for(subscribed.wait(), timeout=1.0)
        assert ring_buffer.subscriber_count() == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_handler_keepalive_emitted() -> None:
    """Keepalive comment is emitted when no entries arrive in time."""
    ring_buffer = RingBufferHandler()
    subscribed = asyncio.Event()
    original_subscribe = ring_buffer.subscribe

    def _notifying_sub(*, maxsize: int | None = None) -> LogSubscriberQueue:
        q = original_subscribe(maxsize=maxsize)
        subscribed.set()
        return q

    ring_buffer.subscribe = _notifying_sub  # type: ignore[method-assign]

    handler = make_log_stream_handler(
        ring_buffer,
        expected_token=None,
        auth_required=False,
        subscriber_queue_size=100,
        keepalive_interval=0.01,  # very short for the test
    )

    written: list[bytes] = []
    stream_response = MagicMock(spec=web.StreamResponse)
    stream_response.prepare = AsyncMock()
    stream_response.write = AsyncMock(side_effect=lambda data: written.append(data))

    request = MagicMock(spec=web.Request)
    request.headers = {}
    url_mock = MagicMock()
    url_mock.query = {}
    request.rel_url = url_mock

    with patch("domovoy.core.services.webapi.log_stream.web.StreamResponse", return_value=stream_response):
        task = asyncio.create_task(handler(request))
        await asyncio.wait_for(subscribed.wait(), timeout=1.0)

        # Wait for at least one write (a keepalive)
        deadline = asyncio.get_event_loop().time() + 1.0
        while len(written) < 1 and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.01)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    keepalive_chunks = [c for c in written if c.startswith(b":")]
    assert len(keepalive_chunks) >= 1


# ---------------------------------------------------------------------------
# Integration tests with full aiohttp app
# ---------------------------------------------------------------------------


class TestLogStreamIntegration(AioHTTPTestCase):
    """Integration tests via build_webapi_application."""

    _ring_buffer: RingBufferHandler

    async def get_application(self) -> web.Application:
        self._ring_buffer = RingBufferHandler()
        return _make_app(
            enabled=True,
            auth_required=False,
            ring_buffer=self._ring_buffer,
            keepalive_interval=0.0,
        )

    async def test_endpoint_exists_and_returns_200(self) -> None:
        """GET /logs/stream returns 200 with text/event-stream content type."""
        async with self.client.request("GET", LOG_STREAM_PATH) as resp:
            assert resp.status == 200
            assert "text/event-stream" in resp.headers.get("Content-Type", "")
            resp.close()

    async def test_endpoint_streams_log_entry(self) -> None:
        """GET /logs/stream delivers a new log entry as SSE."""
        ring_buffer = self._ring_buffer
        received: list[bytes] = []

        async def _consume() -> None:
            async with self.client.request("GET", LOG_STREAM_PATH) as resp:
                assert resp.status == 200
                # Read chunks until we find a data: frame
                async for chunk, _ in resp.content.iter_chunks():
                    received.append(chunk)
                    if any(b"data: " in c for c in received):
                        break

        task = asyncio.create_task(_consume())
        # Give the handler time to subscribe
        await asyncio.sleep(0.05)
        ring_buffer.emit(_make_record("hello from stream"))
        await asyncio.wait_for(task, timeout=2.0)

        all_data = b"".join(received)
        assert b"data: " in all_data
        # Find and parse the data frame
        for line in all_data.split(b"\n"):
            if line.startswith(b"data: "):
                payload = json.loads(line[len(b"data: ") :])
                assert payload["message"] == "hello from stream"
                break


class TestLogStreamAuthRequired(AioHTTPTestCase):
    """Integration tests for auth-required SSE endpoint."""

    async def get_application(self) -> web.Application:
        self._ring_buffer = RingBufferHandler()
        return _make_app(
            enabled=True,
            auth_required=True,
            auth_token="test-token",
            ring_buffer=self._ring_buffer,
            keepalive_interval=0.0,
        )

    async def test_no_auth_returns_401(self) -> None:
        """GET /logs/stream without auth returns 401."""
        resp = await self.client.request("GET", LOG_STREAM_PATH)
        assert resp.status == 401

    async def test_wrong_token_returns_401(self) -> None:
        """GET /logs/stream with wrong token returns 401."""
        resp = await self.client.request("GET", LOG_STREAM_PATH, headers={"Authorization": "Bearer wrong-token"})
        assert resp.status == 401

    async def test_bearer_header_grants_access(self) -> None:
        """GET /logs/stream with correct bearer header is accepted."""
        async with self.client.request("GET", LOG_STREAM_PATH, headers={"Authorization": "Bearer test-token"}) as resp:
            assert resp.status == 200
            resp.close()

    async def test_query_param_token_grants_access(self) -> None:
        """GET /logs/stream with ?token= query param is accepted."""
        async with self.client.request("GET", f"{LOG_STREAM_PATH}?token=test-token") as resp:
            assert resp.status == 200
            resp.close()


class TestLogStreamDisabled(AioHTTPTestCase):
    """When log_stream is disabled, the /logs/stream route is not mounted."""

    async def get_application(self) -> web.Application:
        return _make_app(enabled=False)

    async def test_endpoint_not_found(self) -> None:
        """GET /logs/stream returns 404 when disabled."""
        resp = await self.client.request("GET", LOG_STREAM_PATH)
        assert resp.status == 404
