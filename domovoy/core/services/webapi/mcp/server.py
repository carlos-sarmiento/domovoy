"""Wire MCP tools onto Streamable HTTP.

The MCP SDK's `StreamableHTTPSessionManager.handle_request` is an ASGI callable
(`scope, receive, send`). aiohttp speaks its own request/response protocol, so
this module includes a small ASGI <-> aiohttp bridge plus the lifespan
plumbing required by the session manager (it must run inside an
`async with mgr.run():` block).

NOTE: `tail_logs` is intentionally not exposed in the tool list. Streamable
HTTP can carry server-initiated notifications, but the SDK's `@call_tool`
contract returns a single result, so wiring an open-ended log stream requires
a dedicated MCP notification channel that we have not yet built. A future
task can add it; for now, MCP clients can poll `get_logs`.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, cast
from weakref import WeakSet

from aiohttp import web
from mcp.server import Server
from mcp.server.session import ServerSession
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import TextContent, Tool

from domovoy.core.logging import get_logger

from .auth import TokenSource, bearer_token_middleware
from .tools import McpTools

_logcore = get_logger(__name__)

MCP_PATH = "/mcp"

# The single tool an unactivated session sees. Calling it unlocks the rest of
# the catalog and triggers a tools/list_changed notification.
ACTIVATE_TOOL = Tool(
    name="activate",
    description=(
        "Unlock the rest of the Domovoy MCP toolset for this session. Until "
        "this is called, the other tools (list_apps, get_app, list_callbacks, "
        "get_callback_history, get_logs, find_failing_apps, get_engine_stats, "
        "get_recent_reloads, get_watchdog_history, list_servent_entities, "
        "get_entity_state, search_entities, get_app_source, list_webhooks, "
        "get_recent_errors_summary, get_entity_history, list_app_actions, "
        "invoke_app_action, restart_app, reload, shutdown_engine, and — when "
        "enabled — fire_event) are hidden — call this once at "
        "the start of your session and then re-fetch tools/list to see them. "
        "Idempotent."
    ),
    inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
)

_LOG_LEVELS = ["TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
_APP_STATUSES = [
    "created",
    "initializing",
    "running",
    "finalizing",
    "terminated",
    "failed",
]


TOOLS: list[Tool] = [
    Tool(
        name="list_apps",
        description="List all registered apps. Optional status filter.",
        inputSchema={
            "type": "object",
            "properties": {"status": {"type": "string", "enum": _APP_STATUSES}},
            "additionalProperties": False,
        },
    ),
    Tool(
        name="get_app",
        description="Get one app's detail by name.",
        inputSchema={
            "type": "object",
            "properties": {"app_name": {"type": "string"}},
            "required": ["app_name"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="list_callbacks",
        description="List all callbacks (scheduler, event, webhook) registered by an app.",
        inputSchema={
            "type": "object",
            "properties": {"app_name": {"type": "string"}},
            "required": ["app_name"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="get_callback_history",
        description=(
            "Per-callback invocation history: 'why did (or didn't) this callback fire?'. "
            "Each newest-first record carries outcome (ok / error / skipped_not_running / "
            "skipped_filtered / skipped_overlap / skipped_missed), duration_ms, trigger_summary, "
            "truncated payload, exception repr, traceback tail, and skip_reason. Get callback ids "
            "from list_callbacks."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "app_name": {"type": "string"},
                "callback_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1},
            },
            "required": ["app_name", "callback_id"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="get_logs",
        description=("Fetch filtered log entries from the ring buffer. `since` is an ISO-8601 timestamp."),
        inputSchema={
            "type": "object",
            "properties": {
                "app_name": {"type": "string"},
                "level": {"type": "string", "enum": _LOG_LEVELS},
                "since": {"type": "string", "format": "date-time"},
                "contains": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1},
            },
            "additionalProperties": False,
        },
    ),
    Tool(
        name="find_failing_apps",
        description="Apps in FAILED state with their most recent error log lines.",
        inputSchema={
            "type": "object",
            "properties": {
                "error_lines": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "additionalProperties": False,
        },
    ),
    Tool(
        name="get_engine_stats",
        description="Engine-level counts of apps by status and total callbacks.",
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    Tool(
        name="get_recent_reloads",
        description=(
            "Recent hot-reload events (newest first): 'did my last save take, which apps "
            "restarted/failed, and is the house still running the OLD code?'. Each record "
            "carries trigger files, modules reloaded, per-app outcomes (before/after status "
            "+ regressed flag), aggregate outcome (ok/partial/aborted/noop), "
            "old_code_still_running, first_error_line, and a one-line summary."
        ),
        inputSchema={
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1}},
            "additionalProperties": False,
        },
    ),
    Tool(
        name="get_watchdog_history",
        description=(
            "Recent watchdog auto-restart records (newest first): 'was this app "
            "auto-restarted after failing, how many times, and did the watchdog give up?'. Each "
            "record carries the app name, attempt number, max-retry cap, backoff waited, outcome "
            "(recovered/retry_scheduled/exhausted), and last error summary."
        ),
        inputSchema={
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1}},
            "additionalProperties": False,
        },
    ),
    Tool(
        name="reload",
        description=(
            "Hot-reload an app on demand by app name or file path, re-importing the module "
            "(unlike restart_app, which only re-initializes). Routes through the same code "
            "path as the file watcher. Returns the resulting reload event."
        ),
        inputSchema={
            "type": "object",
            "properties": {"target": {"type": "string", "minLength": 1}},
            "required": ["target"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="list_app_actions",
        description=(
            "List opt-in app actions exposed to agents. Each record carries "
            "app_name, action name, description, and a JSON params_schema. Only actions an "
            "app explicitly registered via meta.expose_mcp_action appear here — this is the "
            "discovery surface for invoke_app_action. Optional app_name filter."
        ),
        inputSchema={
            "type": "object",
            "properties": {"app_name": {"type": "string"}},
            "additionalProperties": False,
        },
    ),
    Tool(
        name="invoke_app_action",
        description=(
            "Invoke an opt-in app action exposed by an app. MUTATING: requires "
            "confirm=true. Discover actions and their params_schema with list_app_actions. "
            "`args` is validated against the action's declared parameter schema before it runs. "
            "Failures return a structured error and never crash the app or server."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "minLength": 1},
                "action": {"type": "string", "minLength": 1},
                "args": {"type": "object"},
                "confirm": {"type": "boolean"},
            },
            "required": ["app_name", "action", "confirm"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="restart_app",
        description="Restart a single app by name. Requires confirm=true.",
        inputSchema={
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "minLength": 1},
                "confirm": {"type": "boolean"},
            },
            "required": ["app_name", "confirm"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="shutdown_engine",
        description="Shut down the entire Domovoy engine. Requires confirm=true.",
        inputSchema={
            "type": "object",
            "properties": {"confirm": {"type": "boolean"}},
            "required": ["confirm"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="list_servent_entities",
        description="List servent entities created by apps. Supports filtering by app_name.",
        inputSchema={
            "type": "object",
            "properties": {"app_name": {"type": "string"}},
            "additionalProperties": False,
        },
    ),
    Tool(
        name="get_entity_state",
        description=(
            "Return the cached HA state for one entity: state value, "
            "attributes, last_changed, last_updated. No extra HA round-trip — reads "
            "directly from the in-memory state cache. Returns an error when HA is "
            "disabled or the entity is not in the cache."
        ),
        inputSchema={
            "type": "object",
            "properties": {"entity_id": {"type": "string"}},
            "required": ["entity_id"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="search_entities",
        description=(
            "Search HA entities by id, friendly name, area, or label. "
            "Case-insensitive substring match. Returns up to 50 results with state "
            "and registry metadata (area, labels). Returns empty when HA is disabled."
        ),
        inputSchema={
            "type": "object",
            "properties": {"query": {"type": "string", "minLength": 1}},
            "required": ["query"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="get_app_source",
        description=(
            "Return the source file contents of a registered app. "
            "Path-contained to the configured app directory; refuses config/secret "
            "files outside it. Truncates at 100 KB with a truncated flag."
        ),
        inputSchema={
            "type": "object",
            "properties": {"app_name": {"type": "string"}},
            "required": ["app_name"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="list_webhooks",
        description=(
            "List all registered webhook routes across all apps: "
            "path, HTTP methods, and whether a per-webhook auth policy is set."
        ),
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    Tool(
        name="get_recent_errors_summary",
        description=(
            "Grouped ERROR+ log counts per app over the last N hours. "
            "One entry per app with error_count, first/last occurrence timestamps, "
            "and a sample message. Sorted by error_count descending."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "hours": {"type": "number", "minimum": 0, "maximum": 168},
            },
            "additionalProperties": False,
        },
    ),
    Tool(
        name="get_entity_history",
        description=(
            "Fetch recent state-change history for one entity from the HA recorder "
            ". ``hours`` controls the look-back window (default 1, "
            "max 72). Returns the state at each recorded change. Returns an error "
            "when HA is disabled or disconnected."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "entity_id": {"type": "string"},
                "hours": {"type": "number", "minimum": 0, "maximum": 72},
            },
            "required": ["entity_id"],
            "additionalProperties": False,
        },
    ),
]


# The generic escape hatch. Off by default; only appended to the tool
# catalog when webapi.mcp.enable_fire_event is true (and a callable is wired). It
# can drive any HA automation listening for the event, so it is separated from
# the per-action opt-in surface and gated on its own config flag.
FIRE_EVENT_TOOL = Tool(
    name="fire_event",
    description=(
        "Fire a custom event onto the Home Assistant event bus. MUTATING and "
        "config-gated (webapi.mcp.enable_fire_event): requires confirm=true. This is a generic "
        "escape hatch that can trigger any HA automation listening for the event — prefer a "
        "specific app action (invoke_app_action) when one exists."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "event": {"type": "string", "minLength": 1},
            "data": {"type": "object"},
            "confirm": {"type": "boolean"},
        },
        "required": ["event", "confirm"],
        "additionalProperties": False,
    },
)


def _tools_for(mcp_tools: McpTools) -> list[Tool]:
    """Return the tool catalog, including fire_event only when it is enabled."""
    if mcp_tools.allow_fire_event and mcp_tools.fire_event_callable is not None:
        return [*TOOLS, FIRE_EVENT_TOOL]
    return TOOLS


def attach_mcp(
    app: web.Application,
    *,
    token: TokenSource,
    mcp_tools: McpTools,
    instance_name: str = "domovoy",
    require_activation: bool = True,
    auth_required: bool = True,
) -> None:
    """Mount the MCP Streamable HTTP transport on `app` at /mcp.

    Adds the bearer-token middleware (scoped to /mcp) when authentication is
    required and registers GET, POST, and DELETE handlers (the three methods
    the Streamable HTTP transport uses).

    `instance_name` is surfaced as the MCP `Server(name=...)` field — agents
    that connect to multiple Domovoy instances can use it to disambiguate.

    `require_activation` (default True) gates the tool catalog behind a single
    `activate` tool: until the agent calls it, only `activate` is in tools/list.
    After activation the server emits notifications/tools/list_changed and the
    full tool catalog becomes visible. Set False for tests or aggregator
    clients that flatten tool catalogs.
    """
    server = _build_server(
        mcp_tools,
        instance_name=instance_name,
        require_activation=require_activation,
    )
    session_manager = StreamableHTTPSessionManager(
        app=server,
        json_response=False,
        stateless=False,
    )
    handler = _make_aiohttp_handler(session_manager)

    if auth_required:
        app.middlewares.append(bearer_token_middleware(token, path_prefix=MCP_PATH))
    app.cleanup_ctx.append(_make_session_manager_lifespan(session_manager))

    app.router.add_post(MCP_PATH, handler)
    app.router.add_get(MCP_PATH, handler)
    app.router.add_delete(MCP_PATH, handler)


def _build_server(
    tools: McpTools,
    *,
    instance_name: str = "domovoy",
    require_activation: bool = True,
) -> Server[Any, Any]:
    server: Server[Any, Any] = Server(instance_name)

    # Per-session activation state. WeakSet auto-evicts when the ServerSession
    # is garbage collected (i.e. when the underlying HTTP session ends), so
    # there's no manual cleanup hook to wire into session lifecycle.
    activated: WeakSet[ServerSession] = WeakSet()

    def _is_activated() -> bool:
        if not require_activation:
            return True
        try:
            session = server.request_context.session
        except LookupError:
            # No active request context (shouldn't happen from inside handlers).
            return False
        return session in activated

    @server.list_tools()
    async def _list_tools() -> list[Tool]:
        catalog = _tools_for(tools)
        if not require_activation:
            return catalog
        if _is_activated():
            return [ACTIVATE_TOOL, *catalog]
        return [ACTIVATE_TOOL]

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
        if name == "activate":
            if require_activation:
                try:
                    session = server.request_context.session
                except LookupError:
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {
                                    "success": False,
                                    "message": "activation failed: no active MCP session",
                                },
                            ),
                        ),
                    ]
                activated.add(session)
                try:
                    # Notify the client that the catalog has changed.
                    await session.send_tool_list_changed()
                except Exception as exc:
                    _logcore.warning(
                        "activate: tool-list notification failed: {err}",
                        err=str(exc),
                    )
                    return [
                        TextContent(
                            type="text",
                            text=json.dumps(
                                {
                                    "success": True,
                                    "warning": "tool-list notification failed",
                                    "message": "activated; re-fetch tools/list manually",
                                },
                            ),
                        ),
                    ]
            return [
                TextContent(
                    type="text",
                    text=json.dumps(
                        {
                            "success": True,
                            "message": (
                                "activated; re-fetch tools/list to see the full catalog"
                                if require_activation
                                else "no-op (require_activation is disabled in config)"
                            ),
                        },
                    ),
                ),
            ]

        if require_activation and not _is_activated():
            return [
                TextContent(
                    type="text",
                    text=json.dumps(
                        {
                            "error": "session not activated; call the 'activate' tool first",
                        },
                    ),
                ),
            ]

        return await _dispatch(tools, name, arguments)

    return server


async def _dispatch(
    tools: McpTools,
    name: str,
    arguments: dict[str, Any],
) -> list[TextContent]:
    handler_map: dict[str, Callable[..., Awaitable[Any]]] = {
        "list_apps": tools.list_apps,
        "get_app": tools.get_app,
        "list_callbacks": tools.list_callbacks,
        "get_callback_history": tools.get_callback_history,
        "get_logs": tools.get_logs,
        "find_failing_apps": tools.find_failing_apps,
        "get_engine_stats": tools.get_engine_stats,
        "get_recent_reloads": tools.get_recent_reloads,
        "get_watchdog_history": tools.get_watchdog_history,
        "list_servent_entities": tools.list_servent_entities,
        # Home-debugging tools
        "get_entity_state": tools.get_entity_state,
        "search_entities": tools.search_entities,
        "get_app_source": tools.get_app_source,
        "list_webhooks": tools.list_webhooks,
        "get_recent_errors_summary": tools.get_recent_errors_summary,
        "get_entity_history": tools.get_entity_history,
        "reload": tools.reload,
        # App actions + generic event fire
        "list_app_actions": tools.list_app_actions,
        "invoke_app_action": tools.invoke_app_action,
        "fire_event": tools.fire_event,
        "restart_app": tools.restart_app,
        "shutdown_engine": tools.shutdown_engine,
    }
    if name not in handler_map:
        return [TextContent(type="text", text=json.dumps({"error": f"unknown tool: {name}"}))]
    try:
        arguments = _coerce_tool_arguments(name, arguments)
        result = await handler_map[name](**arguments)
    except ValueError as exc:
        return [TextContent(type="text", text=json.dumps({"error": str(exc)}))]
    return [TextContent(type="text", text=json.dumps(result, default=str))]


def _coerce_tool_arguments(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name != "get_logs" or "since" not in arguments or arguments["since"] is None:
        return arguments

    since = arguments["since"]
    if isinstance(since, dt.datetime):
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("since must include a timezone offset")
        return arguments
    if not isinstance(since, str):
        raise ValueError("since must be an RFC 3339 date-time string")  # noqa: TRY004

    try:
        parsed = dt.datetime.fromisoformat(since)
    except ValueError as exc:
        raise ValueError("since must be an RFC 3339 date-time string") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("since must include a timezone offset")

    return {**arguments, "since": parsed}


def _make_session_manager_lifespan(
    session_manager: StreamableHTTPSessionManager,
) -> Callable[[web.Application], AsyncIterator[None]]:
    """Return an aiohttp cleanup_ctx that drives the session manager's lifespan.

    `StreamableHTTPSessionManager.run()` is an async context manager that owns
    an anyio task group. anyio cancel scopes must be entered and exited from
    the same task — but aiohttp may invoke `cleanup_ctx` startup and teardown
    from different tasks. To bridge that, we spawn a dedicated background task
    that owns the lifespan for its entire duration; startup waits for the
    manager to be running, and cleanup signals the task to exit and awaits it.
    """

    async def _lifespan(_app: web.Application) -> AsyncIterator[None]:
        started = asyncio.Event()
        stop = asyncio.Event()

        async def _runner() -> None:
            async with session_manager.run():
                started.set()
                await stop.wait()

        task = asyncio.create_task(_runner(), name="mcp-session-manager-lifespan")
        # Wait for the manager to be fully started before yielding control to
        # request handling. If the runner raises before signalling started,
        # surface that.
        started_wait = asyncio.create_task(started.wait())
        await asyncio.wait(
            {started_wait, task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        started_wait.cancel()
        # Use started.is_set() rather than `started_wait in done` — the runner
        # can both set the event and immediately raise within one loop tick,
        # in which case `done` would contain `task` as well as `started_wait`
        # but the manager actually came up cleanly enough to expose state.
        if not started.is_set():
            # Runner exited before signalling started — propagate its exception
            # if it raised, then ensure the task is fully torn down before
            # bubbling out of the lifespan.
            exc: BaseException | None = None
            if task.done():
                with contextlib.suppress(asyncio.CancelledError):
                    exc = task.exception()
            stop.set()
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            if exc is not None:
                raise exc
            msg = "MCP session manager exited before startup completed"
            raise RuntimeError(msg)

        try:
            yield
        finally:
            stop.set()
            try:
                await task
            except asyncio.CancelledError:
                # Cooperative shutdown — nothing to log.
                pass
            except Exception as exc:
                _logcore.warning(
                    "MCP session manager task raised on shutdown: {exc}",
                    exc=exc,
                )

    return _lifespan


def _make_aiohttp_handler(
    session_manager: StreamableHTTPSessionManager,
) -> Callable[[web.Request], Awaitable[web.StreamResponse]]:
    """Build an aiohttp handler that bridges aiohttp <-> ASGI for the MCP transport."""

    async def handler(request: web.Request) -> web.StreamResponse:
        scope = _build_asgi_scope(request)
        receive = _make_receive(request)
        response = web.StreamResponse()
        send = _make_send(request, response)

        try:
            # The ASGI Scope/Receive/Send protocols use MutableMapping[str, Any];
            # our concrete dict[str, Any] is structurally compatible. Cast keeps
            # pyright happy without pulling in the asgiref types just for hints.
            await session_manager.handle_request(
                cast("Any", scope),
                cast("Any", receive),
                cast("Any", send),
            )

            # If the ASGI side never started a response (e.g. the SDK fast-pathed an
            # error before sending http.response.start), surface that as a 500 so
            # aiohttp doesn't choke on an unprepared response.
            if not response.prepared:
                return web.Response(status=500, text="MCP handler did not produce a response")
            try:
                await response.write_eof()
            except ConnectionResetError:
                # Client went away mid-flush; nothing useful to log.
                pass
            except Exception as exc:
                # RuntimeError here usually means a state-machine bug worth seeing.
                _logcore.debug("write_eof on MCP response raised: {exc}", exc=exc)
            return response
        finally:
            receive.close()

    return handler


def _build_asgi_scope(request: web.Request) -> dict[str, Any]:
    server_host = request.url.host or "localhost"
    server_port = request.url.port or 0
    client = (request.remote, 0) if request.remote else None
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "method": request.method,
        "path": request.path,
        "raw_path": request.path.encode("utf-8"),
        "query_string": request.query_string.encode("utf-8"),
        "root_path": "",
        "scheme": request.scheme,
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in request.headers.items()],
        "server": (server_host, server_port),
        "client": client,
        "http_version": "1.1",
    }


_ACTIVE_DISCONNECT_POLLERS = 0


def get_active_disconnect_pollers() -> int:
    return _ACTIVE_DISCONNECT_POLLERS


class _AiohttpReceive:
    """ASGI `receive` callable backed by an aiohttp request.

    After the request body is fully delivered, subsequent calls to `receive()`
    block until the client actually disconnects rather than returning
    `http.disconnect` immediately. SSE/streaming responses register a
    disconnect listener on `receive`; an early `http.disconnect` is
    interpreted as the client going away and would cancel the response before
    any events are flushed.

    Real disconnects are detected via a low-frequency poll of the underlying
    transport's `is_closing()`. aiohttp does not expose a per-request
    disconnect signal, and waiting on `body_reader.read()` after EOF returns
    immediately, so polling is the simplest reliable signal we have.
    """

    def __init__(self, request: web.Request) -> None:
        self._request = request
        self._body_reader = request.content
        self._body_drained = False
        self._disconnect_event = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self._timer: asyncio.TimerHandle | None = None
        self._closed = False
        self._schedule_watch()

    async def __call__(self) -> dict[str, Any]:
        if not self._body_drained:
            chunk = await self._body_reader.read(65536)
            if not chunk:
                self._body_drained = True
                return {"type": "http.request", "body": b"", "more_body": False}
            more = not self._body_reader.at_eof()
            if not more:
                self._body_drained = True
            return {"type": "http.request", "body": chunk, "more_body": more}

        # Body fully drained. Block until the disconnect poller fires.
        await self._disconnect_event.wait()
        return {"type": "http.disconnect"}

    def close(self) -> None:
        self._closed = True
        self._disconnect_event.set()
        self._cancel_timer()

    def _schedule_watch(self) -> None:
        global _ACTIVE_DISCONNECT_POLLERS
        if self._closed:
            return
        self._timer = self._loop.call_later(0.5, self._watch_for_disconnect)
        _ACTIVE_DISCONNECT_POLLERS += 1

    def _cancel_timer(self) -> None:
        global _ACTIVE_DISCONNECT_POLLERS
        if self._timer is None:
            return
        if not self._timer.cancelled():
            self._timer.cancel()
            _ACTIVE_DISCONNECT_POLLERS -= 1
        self._timer = None

    def _mark_timer_fired(self) -> None:
        global _ACTIVE_DISCONNECT_POLLERS
        if self._timer is None:
            return
        self._timer = None
        _ACTIVE_DISCONNECT_POLLERS -= 1

    def _watch_for_disconnect(self) -> None:
        self._mark_timer_fired()
        if self._closed or self._disconnect_event.is_set():
            return
        transport = self._request.transport
        if transport is None or transport.is_closing():
            self._disconnect_event.set()
            return
        self._schedule_watch()


def _make_receive(request: web.Request) -> _AiohttpReceive:
    return _AiohttpReceive(request)


def _make_send(
    request: web.Request,
    response: web.StreamResponse,
) -> Callable[[dict[str, Any]], Awaitable[None]]:
    async def send(message: dict[str, Any]) -> None:
        msg_type = message["type"]
        if msg_type == "http.response.start":
            response.set_status(message["status"])
            for raw_key, raw_value in message.get("headers", []):
                key = raw_key.decode("latin-1")
                value = raw_value.decode("latin-1")
                # aiohttp sets Content-Length / Transfer-Encoding itself; setting
                # them explicitly here can produce conflicting headers. Skip them.
                if key.lower() in ("content-length", "transfer-encoding"):
                    continue
                response.headers[key] = value
            await response.prepare(request)
        elif msg_type == "http.response.body":
            body = message.get("body", b"")
            if body:
                await response.write(body)
            # We close the response in the outer handler via write_eof to keep
            # all teardown in one place.
        else:
            _logcore.debug("Unhandled ASGI send message type: {msg_type}", msg_type=msg_type)

    return send
