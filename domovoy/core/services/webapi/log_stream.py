r"""Live log streaming via Server-Sent Events (SSE).

Endpoint: GET /logs/stream

Authentication (when auth_required is True):
  - ``Authorization: Bearer <token>`` header (primary; used by fetch/polyfill)
  - ``?token=<token>`` query parameter (fallback for the built-in browser
    ``EventSource`` API which cannot set custom headers)

Query parameters (all optional):
  - ``app_name``: filter to entries for a specific app (suffix-match, same logic
    as get_logs / tail_logs)
  - ``level``: minimum log level (TRACE, DEBUG, INFO, WARNING, ERROR, CRITICAL)
  - ``contains``: substring filter applied case-insensitively to message text

Slow-client behavior: bounded asyncio.Queue (maxsize from LogStreamConfig).
When the queue is full, the oldest entry is evicted and a drop notice is emitted
as an ``event: dropped`` SSE frame before the next real entry.  This prevents
the streaming task from exerting memory pressure on a lagging client and
respects the ring-buffer subscriber bounds.

CORS: the endpoint participates in the standard CORS middleware already applied
to the aiohttp app.  Set ``webapi.cors_allowed_origins`` to include the
dashboard origin so browsers can connect.

SSE format:
  - Log entry: ``data: <json>\n\n`` (no event type — default message event)
  - Drop notice: ``event: dropped\ndata: {"type":"dropped_log_entries","dropped_count":N}\n\n``
  - Keepalive: ``: keepalive\n\n`` (SSE comment; ignored by EventSource parsers)
"""

from __future__ import annotations

import asyncio
import hmac
import json
import time
from collections.abc import Callable, Coroutine
from typing import Any

from aiohttp import web

from domovoy.core.logging import get_logger, parse_log_level
from domovoy.core.logging.ring_buffer_handler import LogEntry, LogSubscriberQueue, RingBufferHandler

_logcore = get_logger(__name__)

LOG_STREAM_PATH = "/logs/stream"

# Type alias: str | SecretRef | callable | None — avoid circular import by using Any
_TokenSource = str | Any | None


def _resolve_token(token_source: _TokenSource) -> str | None:
    """Resolve a token source to a plain string (or None).

    Mirrors ``mcp/auth.py::resolve_token`` without importing from the mcp
    sub-package (avoids a circular dependency).
    """
    if token_source is None:
        return None
    # SecretRef duck-type: has a `.value` property
    if hasattr(token_source, "value"):
        val = token_source.value  # type: ignore[union-attr]
        return str(val) if val is not None else None
    if callable(token_source):
        result = token_source()
        return str(result) if result is not None else None
    return str(token_source)


def _serialize_entry(entry: LogEntry) -> bytes:
    """Format a LogEntry as an SSE ``data:`` frame (UTF-8 bytes)."""
    payload = {
        "timestamp": entry.timestamp.isoformat(),
        "level": entry.level,
        "logger_name": entry.logger_name,
        "app_name": entry.app_name,
        "message": entry.message,
    }
    return f"data: {json.dumps(payload)}\n\n".encode()


def _drop_notice(dropped: int) -> bytes:
    """Format a drop notice as an SSE ``event: dropped`` frame (UTF-8 bytes)."""
    payload = {"type": "dropped_log_entries", "dropped_count": dropped}
    return f"event: dropped\ndata: {json.dumps(payload)}\n\n".encode()


def _keepalive() -> bytes:
    """SSE comment used as a keepalive (ignored by EventSource parsers)."""
    return b": keepalive\n\n"


def _entry_matches(
    entry: LogEntry,
    *,
    app_name_filter: str | None,
    min_level: int | None,
    needle: str | None,
) -> bool:
    if app_name_filter is not None and not (
        entry.app_name == app_name_filter
        or (entry.app_name is not None and entry.app_name.endswith(f".{app_name_filter}"))
    ):
        return False
    if min_level is not None and entry.level_no < min_level:
        return False
    return not (needle is not None and needle not in entry.message.lower())


def check_sse_auth(
    request: web.Request,
    *,
    expected_token: str | None,
    auth_required: bool,
) -> web.Response | None:
    """Check SSE authentication. Returns a Response on failure, None on success.

    Accepts bearer token in ``Authorization: Bearer`` header **or** the
    ``?token=`` query parameter (browser ``EventSource`` cannot set headers).
    """
    if not auth_required:
        return None

    if not expected_token:
        _logcore.warning("SSE: auth_required but no token configured; rejecting")
        return web.Response(status=403, text="forbidden")

    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        provided = header[len("Bearer ") :].strip()
    else:
        provided = request.rel_url.query.get("token", "")

    if not provided or not hmac.compare_digest(
        provided.encode("utf-8"),
        expected_token.encode("utf-8"),
    ):
        return web.Response(status=401, text="unauthorized")

    return None


def make_log_stream_handler(
    ring_buffer: RingBufferHandler,
    *,
    expected_token: str | None,
    auth_required: bool,
    subscriber_queue_size: int,
    keepalive_interval: float,
    token_source: _TokenSource = None,
) -> Callable[[web.Request], Coroutine[Any, Any, web.StreamResponse]]:
    """Return an aiohttp GET handler for ``GET /logs/stream``.

    Args:
        ring_buffer: The shared RingBufferHandler whose subscriber API is reused.
        expected_token: Pre-resolved token for simple string tokens.  Ignored
            when ``token_source`` is provided (allows SecretRef lazy resolution).
        auth_required: When False, all requests are accepted without a token.
        subscriber_queue_size: Bounded asyncio.Queue size per connected client.
        keepalive_interval: Seconds between keepalive SSE comments; 0 to disable.
        token_source: Optional raw token source (str, SecretRef, or callable).
            When set, the token is re-resolved on every request so SecretRef
            vault hot-reloads propagate without a restart.

    """

    async def handler(request: web.Request) -> web.StreamResponse:
        # Resolve token fresh on each request so SecretRef picks up vault changes.
        token = _resolve_token(token_source) if token_source is not None else expected_token
        auth_fail = check_sse_auth(request, expected_token=token, auth_required=auth_required)
        if auth_fail is not None:
            return auth_fail

        # Parse and validate filters from query parameters.
        app_name_filter: str | None = request.rel_url.query.get("app_name") or None
        level_param: str | None = request.rel_url.query.get("level") or None
        contains_param: str | None = request.rel_url.query.get("contains") or None

        min_level: int | None = None
        if level_param:
            try:
                min_level = parse_log_level(level_param)
            except (ValueError, KeyError):
                return web.Response(
                    status=400,
                    content_type="application/json",
                    text=json.dumps({"error": f"unknown log level: {level_param!r}"}),
                )

        needle: str | None = contains_param.lower() if contains_param else None

        # Start the SSE response.
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",  # disable nginx proxy buffering
            },
        )
        await response.prepare(request)

        queue: LogSubscriberQueue = ring_buffer.subscribe(maxsize=subscriber_queue_size)
        last_keepalive = time.monotonic()
        try:
            while True:
                # Compute wait time to next keepalive.
                if keepalive_interval > 0:
                    elapsed = time.monotonic() - last_keepalive
                    timeout: float | None = max(0.05, keepalive_interval - elapsed)
                else:
                    timeout = None  # wait indefinitely (keepalives disabled)

                try:
                    entry: LogEntry = await asyncio.wait_for(queue.get(), timeout=timeout)
                except TimeoutError:
                    try:
                        await response.write(_keepalive())
                    except Exception:
                        break
                    last_keepalive = time.monotonic()
                    continue

                # Report any entries the bounded queue evicted for a slow client.
                dropped = queue.consume_dropped_count()
                if dropped:
                    try:
                        await response.write(_drop_notice(dropped))
                    except Exception:
                        break

                if not _entry_matches(entry, app_name_filter=app_name_filter, min_level=min_level, needle=needle):
                    continue

                try:
                    await response.write(_serialize_entry(entry))
                except Exception:
                    break

                last_keepalive = time.monotonic()
        finally:
            ring_buffer.unsubscribe(queue)

        return response

    return handler
