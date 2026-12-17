from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from aiohttp import web
from aiohttp.typedefs import Handler, Middleware
from cross_web import HTTPException

from domovoy.core.configuration import WebApiConfig
from domovoy.core.logging import get_logger, get_ring_buffer_handler, parse_log_level
from domovoy.core.services.service import DomovoyService, DomovoyServiceResources
from domovoy.plugins.callbacks.webhook_data import WebhookRawResponse

from .dashboard import DASHBOARD_PATH, register_dashboard_routes
from .graphql import GraphQLQueryLimits, SecureGraphQLView
from .healthz import healthz_handler
from .log_stream import LOG_STREAM_PATH, make_log_stream_handler
from .mcp.auth import bearer_token_middleware, resolve_token
from .mcp.server import attach_mcp
from .mcp.tools import McpTools
from .metrics import metrics_handler
from .openapi import OPENAPI_PATH, register_openapi_route
from .schema import build_schema

_logcore = get_logger(__name__)

GRAPHQL_PATH = "/graphql"
WEBHOOK_PATH_PREFIX = "/apps"
HEALTHZ_PATH = "/healthz"
METRICS_PATH = "/metrics"


def build_webapi_application(
    resources: DomovoyServiceResources,
    webapi_config: WebApiConfig,
) -> web.Application:
    webapi_config.validate()

    app = web.Application(
        client_max_size=webapi_config.webhooks.client_max_size,
        middlewares=[_cors_middleware(webapi_config.cors_allowed_origins)],
    )

    # Register /healthz (unauthenticated, always available)
    async def healthz_route(_request: web.Request) -> web.Response:
        return await healthz_handler(resources.get_all_apps_by_name, resources.get_engine_info)

    app.router.add_get(HEALTHZ_PATH, healthz_route)
    _logcore.info("Health check endpoint enabled at {path}", path=HEALTHZ_PATH)

    # Register /metrics (Prometheus-style metrics, unauthenticated)
    if webapi_config.metrics.enabled:
        async def metrics_route(_request: web.Request) -> web.Response:
            return await metrics_handler(
                resources.get_all_apps_by_name,
                resources.get_engine_info,
                resources.get_reload_count,
            )

        app.router.add_get(METRICS_PATH, metrics_route)
        _logcore.info("Metrics endpoint enabled at {path}", path=METRICS_PATH)
    else:
        _logcore.info("Metrics endpoint disabled")

    if webapi_config.graphql.enabled:
        _logcore.info("GraphQL endpoint enabled")
        schema = build_schema(
            get_all_apps_by_name=resources.get_all_apps_by_name,
            get_log_entries=get_ring_buffer_handler().get_entries,
            # In-memory floor for log fall-through queries.
            log_floor_source=get_ring_buffer_handler().oldest_timestamp,
            request_shutdown=resources.request_shutdown,
            enable_shutdown_mutation=webapi_config.graphql.enable_shutdown_mutation,
            get_reload_history=resources.get_reload_history,
            reload_on_demand=resources.reload_on_demand,
            enable_reload_mutation=resources.reload_on_demand is not None,
            restart_app=resources.restart_app,
            hass_core=resources.hass_core,
        )
        if webapi_config.graphql.auth_required:
            app.middlewares.append(bearer_token_middleware(webapi_config.auth_token, path_prefix=GRAPHQL_PATH))
        graphql_view = SecureGraphQLView(
            schema=schema,
            graphql_ide="graphiql" if webapi_config.graphql.development_mode else None,
            allow_queries_via_get=webapi_config.graphql.development_mode,
            limits=GraphQLQueryLimits(
                max_depth=webapi_config.graphql.max_depth,
                max_fields=webapi_config.graphql.max_fields,
                max_aliases=webapi_config.graphql.max_aliases,
                allow_introspection=webapi_config.graphql.development_mode,
            ),
        )

        async def graphql_handler(request: web.Request) -> web.StreamResponse:
            try:
                return await graphql_view.run(request)
            except HTTPException as exc:
                return web.Response(status=exc.status_code, text=exc.reason)

        app.router.add_route("*", GRAPHQL_PATH, graphql_handler)
    else:
        _logcore.info("GraphQL endpoint disabled")

    if webapi_config.webhooks.enabled:
        _logcore.info("Webhook endpoint enabled")
        webhook_token = webapi_config.webhooks.auth_token or webapi_config.auth_token
        if webapi_config.webhooks.auth_required:
            # Build a per-request bypass check so webhooks that have
            # their own auth policy skip the global gate.  The bypass reads the
            # app_name and webhook_path from the route match-info, which aiohttp
            # populates before middleware runs for named-variable routes.
            webhook_has_own_auth = resources.webhook_has_own_auth

            def _webhook_bypass(request: web.Request) -> bool:
                if webhook_has_own_auth is None:
                    return False
                app_name = request.match_info.get("app_name", "")
                webhook_path = request.match_info.get("webhook_path", "")
                if not app_name:
                    return False
                return webhook_has_own_auth(app_name, webhook_path)

            app.middlewares.append(
                bearer_token_middleware(
                    webhook_token,
                    path_prefix=WEBHOOK_PATH_PREFIX,
                    path_bypass=_webhook_bypass,
                ),
            )
        # Register GET alongside POST so apps that call
        # listen_webhook(..., methods=["GET", ...]) can receive camera pings,
        # Tasmota rules, and other GET-only senders.  The invoke_webhook layer
        # enforces the per-webhook allowed-methods list and returns 405 for paths
        # that haven't opted in.
        webhook_handler = _make_webhook_handler(resources.invoke_webhook, webapi_config)
        app.router.add_post(
            "/apps/{app_name}/{webhook_path:.*}",
            webhook_handler,
        )
        app.router.add_get(
            "/apps/{app_name}/{webhook_path:.*}",
            webhook_handler,
        )
    else:
        _logcore.info("Webhook endpoint disabled")

    if webapi_config.log_stream.enabled:
        _logcore.info("Log stream (SSE) endpoint enabled at {path}", path=LOG_STREAM_PATH)
        _ls_ring_buffer = get_ring_buffer_handler()
        _ls_cfg = webapi_config.log_stream
        _ls_token_source = _ls_cfg.auth_token or webapi_config.auth_token

        # Build a single SSE handler that resolves the token lazily per request
        # so SecretRef values from the vault rotate without a restart.
        _sse_handler = make_log_stream_handler(
            _ls_ring_buffer,
            expected_token=resolve_token(_ls_token_source),
            auth_required=_ls_cfg.auth_required,
            subscriber_queue_size=_ls_cfg.subscriber_queue_size,
            keepalive_interval=_ls_cfg.keepalive_interval,
            token_source=_ls_token_source,
        )
        app.router.add_get(LOG_STREAM_PATH, _sse_handler)
    else:
        _logcore.info("Log stream (SSE) endpoint disabled")

    if webapi_config.mcp.enabled:
        _logcore.info("MCP endpoint enabled")

        # Apply the shared ring buffer's capture level + size from MCP config.
        # The buffer is initialised at module import time with level=0 and
        # maxlen=5000 (defaults); we override here so config controls what MCP
        # `get_logs` and GraphQL `logs` can ever return.
        ring_buffer = get_ring_buffer_handler()
        mcp_log_level = parse_log_level(webapi_config.mcp.log_level)
        ring_buffer.setLevel(mcp_log_level)
        ring_buffer.set_maxlen(webapi_config.mcp.log_buffer_size)
        _logcore.info(
            "MCP ring buffer configured: level={level_name} ({level_no}), maxlen={maxlen}",
            level_name=webapi_config.mcp.log_level.upper(),
            level_no=mcp_log_level,
            maxlen=webapi_config.mcp.log_buffer_size,
        )

        mcp_tools = McpTools(
            get_all_apps_by_name=resources.get_all_apps_by_name,
            get_failed_app_infos=resources.get_failed_app_infos,
            get_log_entries=ring_buffer.get_entries,
            # In-memory floor for log fall-through queries.
            log_floor_source=ring_buffer.oldest_timestamp,
            subscribe_logs=ring_buffer.subscribe,
            unsubscribe_logs=ring_buffer.unsubscribe,
            restart_app_callable=resources.restart_app,
            request_shutdown=resources.request_shutdown,
            get_reload_history=resources.get_reload_history,
            reload_on_demand=resources.reload_on_demand,
            watchdog_history_source=resources.get_watchdog_history,
            # Home-debugging tools
            hass_core=resources.hass_core,
            app_path=resources.app_path,
            # Generic fire_event tool, config-gated + off by default.
            fire_event_callable=resources.fire_event,
            allow_fire_event=webapi_config.mcp.enable_fire_event,
        )
        auth_token = webapi_config.mcp.auth_token
        attach_mcp(
            app,
            token=auth_token,
            mcp_tools=mcp_tools,
            instance_name=webapi_config.mcp.instance_name,
            require_activation=webapi_config.mcp.require_activation,
            auth_required=webapi_config.mcp.auth_required,
        )
    else:
        _logcore.info("MCP endpoint disabled")

    # The public OpenAPI document (unauthenticated, always available). It
    # lists the routes registered above, so it is built on first request.
    register_openapi_route(app)
    _logcore.info("OpenAPI document enabled at {path}", path=OPENAPI_PATH)

    # The dashboard is registered LAST so its "/" route never
    # shadows a more specific prefixed route (aiohttp matches by registration
    # order for equal specificity; "/" is a distinct, non-overlapping path).
    # It serves only static, unauthenticated files (HTML + vendored htmx); all
    # data/actions flow through the authenticated GraphQL endpoint.
    if webapi_config.dashboard.enabled:
        _logcore.info("Dashboard enabled at {path}", path=DASHBOARD_PATH)
        register_dashboard_routes(app)
    else:
        _logcore.info("Dashboard disabled")

    return app


class DomovoyWebApi(DomovoyService):
    __resources: DomovoyServiceResources
    __webapi_config: WebApiConfig
    __runner: web.AppRunner | None

    def __init__(
        self,
        resources: DomovoyServiceResources,
        webapi_config: WebApiConfig,
    ) -> None:
        super().__init__(resources)
        self.__resources = resources
        self.__webapi_config = webapi_config
        self.__runner = None

    def start(self) -> None:
        _logcore.info("Configuring webapi")
        app = build_webapi_application(self.__resources, self.__webapi_config)

        # set up the web server
        runner = web.AppRunner(app)
        self.__runner = runner

        async def app_run() -> None:
            address = self.__webapi_config.address
            port = self.__webapi_config.port

            _logcore.info(
                "Starting webapi on address: {address}:{port}",
                address=address,
                port=port,
            )
            await runner.setup()
            await web.TCPSite(
                runner,
                address,
                port,
            ).start()

        asyncio.get_event_loop().create_task(app_run(), name="webapi")

    async def stop(self) -> None:
        _logcore.info("Stopping webapi")

        # start() may have never run or failed before assigning the runner
        # (e.g. config validation error); stop() must still be safe to call.
        if self.__runner is None:
            return

        await self.__runner.cleanup()
        self.__runner = None


def _make_webhook_handler(
    invoke_webhook: Callable[..., Awaitable[tuple[int, str | WebhookRawResponse]]] | None,
    webapi_config: WebApiConfig,
) -> Callable[[web.Request], Awaitable[web.Response]]:
    async def webhook_handler(request: web.Request) -> web.Response:
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        if invoke_webhook is None:
            return _json_error(503, "Webhook handler not configured")

        app_name = request.match_info["app_name"]
        webhook_path = request.match_info["webhook_path"]
        if not _is_valid_webhook_target(app_name, webhook_path, webapi_config):
            _logcore.warning(
                "Rejected invalid webhook request {request_id}: app={app_name!r} path={path!r}",
                request_id=request_id,
                app_name=_sanitize_for_log(app_name),
                path=_sanitize_for_log(webhook_path),
            )
            return _json_error(400, "Invalid webhook request")

        raw_body = await request.read()
        headers = request.headers.copy()
        query = request.query.copy()  # pyright: ignore[reportAttributeAccessIssue] -- MultiDict.copy() exists at runtime; multidict stubs omit it

        status, body = await invoke_webhook(
            app_name,
            webhook_path,
            raw_body,
            headers,
            query,
            request_id=request_id,
            method=request.method,
        )

        if status == 204:
            return web.Response(status=204)

        if isinstance(body, WebhookRawResponse):
            return web.Response(
                status=status,
                body=body.body,
                content_type=body.content_type,
            )

        return web.Response(
            status=status,
            content_type="application/json",
            text=body,
        )

    return webhook_handler


def _is_valid_webhook_target(app_name: str, webhook_path: str, webapi_config: WebApiConfig) -> bool:
    if not _is_valid_path_value(app_name, max_length=webapi_config.webhooks.max_app_name_length):
        return False
    if not _is_valid_path_value(webhook_path, max_length=webapi_config.webhooks.max_webhook_path_length):
        return False
    return all(_is_valid_path_segment(segment) for segment in webhook_path.split("/"))


def _is_valid_path_value(value: str, *, max_length: int) -> bool:
    return 0 < len(value) <= max_length and "\\" not in value and not _has_control_characters(value)


def _is_valid_path_segment(segment: str) -> bool:
    if not segment or segment in (".", ".."):
        return False
    return ".." not in segment


def _has_control_characters(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _sanitize_for_log(value: str) -> str:
    return "".join(char if 32 <= ord(char) < 127 else "?" for char in value)[:128]


def _json_error(status: int, message: str) -> web.Response:
    return web.Response(
        status=status,
        content_type="application/json",
        text=json.dumps({"error": message}),
    )


def _normalize_origin(origin: str) -> str | None:
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return None
    if not parsed.scheme or not parsed.netloc:
        return None
    netloc = parsed.netloc.lower()
    scheme = parsed.scheme.lower()
    if scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]
    return f"{scheme}://{netloc}"


def _request_origin(request: web.Request) -> str:
    scheme = request.headers.get("X-Forwarded-Proto", request.scheme).split(",", 1)[0].strip()
    host = request.headers.get("X-Forwarded-Host", request.host).split(",", 1)[0].strip()
    return f"{scheme}://{host}"


def _cors_middleware(allowed_origins: list[str]) -> Middleware:
    allowed = {origin for value in allowed_origins if (origin := _normalize_origin(value)) is not None}

    @web.middleware
    async def middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
        origin = request.headers.get("Origin")
        if origin is None:
            return await handler(request)

        normalized_origin = _normalize_origin(origin)
        if normalized_origin is None:
            return web.Response(status=403, text="origin not allowed")
        request_origin = _normalize_origin(_request_origin(request))
        if normalized_origin != request_origin and normalized_origin not in allowed:
            return web.Response(status=403, text="origin not allowed")

        if request.method == "OPTIONS":
            response: web.StreamResponse = web.Response(status=204)
        else:
            response = await handler(request)

        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, Mcp-Session-Id, mcp-session-id"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
        return response

    return middleware
