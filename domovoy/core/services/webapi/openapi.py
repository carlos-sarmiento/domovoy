"""Public OpenAPI document for the Domovoy web API.

``GET``/``HEAD /.well-known/openapi.json`` (the first-party well-known
standard) serves an OpenAPI 3.1 document without authentication. The web API
is configurable, so the document lists only the operations this instance
registered: each registered route is looked up in ``OPERATIONS``. The
dashboard's UI routes are not part of the API and are left out.
"""

from __future__ import annotations

import json
from typing import Any

from aiohttp import web

from .healthz import get_domovoy_version

OPENAPI_PATH = "/.well-known/openapi.json"
OPENAPI_CACHE_CONTROL = "public, max-age=300"

_ERROR = {"type": "object", "required": ["error"], "properties": {"error": {"type": "string"}}}


def _json(schema: dict[str, Any]) -> dict[str, Any]:
    return {"application/json": {"schema": schema}}


def _error(description: str) -> dict[str, Any]:
    return {"description": description, "content": _json({"$ref": "#/components/schemas/Error"})}


_BEARER: list[dict[str, list[str]]] = [{"bearer": []}]

_GRAPHQL = {
    "tags": ["graphql"],
    "summary": "GraphQL endpoint for app status, logs, callbacks and reload/restart mutations",
    "description": "GET queries are accepted only in development mode. Introspection is disabled outside it.",
    "security": _BEARER,
    "requestBody": {
        "content": _json(
            {
                "type": "object",
                "required": ["query"],
                "properties": {
                    "query": {"type": "string"},
                    "variables": {"type": "object", "additionalProperties": True},
                    "operationName": {"type": "string"},
                },
            },
        ),
    },
    "responses": {
        "200": {"description": "GraphQL result", "content": _json({"type": "object", "additionalProperties": True})},
        "400": {"description": "Invalid or over-limit query"},
        "401": _error("Missing or invalid bearer token"),
    },
}

_WEBHOOK_PARAMETERS = [
    {"name": "app_name", "in": "path", "required": True, "schema": {"type": "string"}},
    {
        "name": "webhook_path",
        "in": "path",
        "required": True,
        "schema": {"type": "string"},
        "description": "Webhook path registered by the app; may contain slashes.",
    },
]

_WEBHOOK_RESPONSES = {
    "200": {"description": "The app callback's response (JSON or the app's raw content type)"},
    "204": {"description": "The app callback returned no content"},
    "400": _error("Invalid webhook target"),
    "401": _error("Missing or invalid credential"),
    "403": _error("Credential rejected by the webhook's own auth policy"),
    "404": _error("No webhook registered at this path"),
    "405": _error("Method not enabled for this webhook"),
    "413": _error("Body larger than the webhook's limit"),
    "415": _error("Unsupported content type"),
    "429": _error("Rate limited"),
    "503": _error("Webhook handler not configured"),
}


def _webhook(method: str) -> dict[str, Any]:
    operation: dict[str, Any] = {
        "tags": ["webhooks"],
        "summary": f"Invoke an app webhook ({method})",
        "description": "Global bearer auth unless the webhook declares its own auth policy.",
        "security": _BEARER,
        "parameters": _WEBHOOK_PARAMETERS,
        "responses": _WEBHOOK_RESPONSES,
    }
    if method == "POST":
        operation["requestBody"] = {"content": {"*/*": {"schema": {}}}}
    return operation


def _mcp(method: str, summary: str) -> dict[str, Any]:
    return {
        "tags": ["mcp"],
        "summary": summary,
        "description": "MCP Streamable HTTP transport.",
        "security": _BEARER,
        "parameters": [{"name": "Mcp-Session-Id", "in": "header", "schema": {"type": "string"}}],
        "responses": {
            "200": {"description": "JSON-RPC response or event stream"},
            "202": {"description": "Notification accepted"},
            "401": _error("Missing or invalid bearer token"),
        },
        **(
            {"requestBody": {"required": True, "content": _json({"type": "object", "additionalProperties": True})}}
            if method == "POST"
            else {}
        ),
    }


# (method, canonical aiohttp path) -> OpenAPI operation. "*" is a route that
# accepts every method; it is documented as GET and POST.
OPERATIONS: dict[tuple[str, str], dict[str, Any]] = {
    ("GET", "/healthz"): {
        "tags": ["ops"],
        "summary": "Liveness and engine summary (always 200)",
        "responses": {
            "200": {
                "description": "Engine health",
                "content": _json(
                    {
                        "type": "object",
                        "required": ["status", "uptime_s", "version", "hass_connected", "apps"],
                        "properties": {
                            "status": {"type": "string", "enum": ["ok", "degraded"]},
                            "uptime_s": {"type": "number"},
                            "version": {"type": "string"},
                            "hass_connected": {"type": ["boolean", "null"]},
                            "dry_run": {"type": "boolean"},
                            "apps": {
                                "type": "object",
                                "properties": {
                                    "running": {"type": "integer"},
                                    "failed": {"type": "integer"},
                                    "total": {"type": "integer"},
                                },
                            },
                        },
                    },
                ),
            },
        },
    },
    ("GET", "/metrics"): {
        "tags": ["ops"],
        "summary": "Prometheus metrics",
        "responses": {
            "200": {"description": "Prometheus text format", "content": {"text/plain": {"schema": {"type": "string"}}}},
        },
    },
    ("*", "/graphql"): _GRAPHQL,
    ("POST", "/apps/{app_name}/{webhook_path}"): _webhook("POST"),
    ("GET", "/apps/{app_name}/{webhook_path}"): _webhook("GET"),
    ("GET", "/logs/stream"): {
        "tags": ["ops"],
        "summary": "Live log stream (Server-Sent Events)",
        "security": [{"bearer": []}, {"queryToken": []}],
        "parameters": [
            {"name": "app_name", "in": "query", "schema": {"type": "string"}},
            {
                "name": "level",
                "in": "query",
                "schema": {"type": "string", "enum": ["TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]},
            },
            {"name": "contains", "in": "query", "schema": {"type": "string"}},
        ],
        "responses": {
            "200": {
                "description": "text/event-stream; data frames carry timestamp, level, logger_name, app_name, message",
                "content": {"text/event-stream": {"schema": {"type": "string"}}},
            },
            "400": _error("Unknown log level"),
            "401": _error("Missing or invalid token"),
        },
    },
    ("POST", "/mcp"): _mcp("POST", "Send an MCP JSON-RPC message"),
    ("GET", "/mcp"): _mcp("GET", "Open the MCP server-to-client stream"),
    ("DELETE", "/mcp"): _mcp("DELETE", "End an MCP session"),
}

# UI routes registered by the dashboard; not part of the API document.
UI_PATHS = frozenset({"/", "/static/htmx.min.js"})


def registered_operations(app: web.Application) -> list[tuple[str, str]]:
    """Return the (method, canonical path) of every API route registered on app."""
    found: list[tuple[str, str]] = []
    for route in app.router.routes():
        resource = route.resource
        if resource is None or route.method == "HEAD":
            continue
        path = resource.canonical
        if path in UI_PATHS or path == OPENAPI_PATH:
            continue
        found.append((route.method, path))
    return found


def build_openapi_document(app: web.Application) -> dict[str, Any]:
    paths: dict[str, dict[str, Any]] = {}
    for method, path in registered_operations(app):
        operation = OPERATIONS.get((method, path))
        if operation is None:
            continue
        methods = ["get", "post"] if method == "*" else [method.lower()]
        for name in methods:
            paths.setdefault(path, {})[name] = operation
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Domovoy web API",
            "version": get_domovoy_version(),
            "description": "Engine operations API. Only the parts enabled in this instance's webapi config are listed.",
        },
        "paths": paths,
        "components": {
            "securitySchemes": {
                "bearer": {"type": "http", "scheme": "bearer"},
                "queryToken": {
                    "type": "apiKey",
                    "in": "query",
                    "name": "token",
                    "description": "Log stream only, for browser EventSource clients.",
                },
            },
            "schemas": {"Error": _ERROR},
        },
    }


def register_openapi_route(app: web.Application) -> None:
    """Serve the document; it is built on the first request, once every route is registered."""
    cache: list[bytes] = []

    async def openapi_handler(request: web.Request) -> web.Response:
        if not cache:
            cache.append(json.dumps(build_openapi_document(request.app)).encode())
        return web.Response(
            body=cache[0],
            content_type="application/json",
            headers={"Cache-Control": OPENAPI_CACHE_CONTROL},
        )

    app.router.add_get(OPENAPI_PATH, openapi_handler)
