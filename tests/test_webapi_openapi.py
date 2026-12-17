"""The public OpenAPI document at ``/.well-known/openapi.json``."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from domovoy.core.configuration import (
    DashboardConfig,
    GraphQLConfig,
    LogStreamConfig,
    McpConfig,
    MetricsConfig,
    WebApiConfig,
    WebhooksConfig,
)
from domovoy.core.logging.ring_buffer_handler import RingBufferHandler
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.core.services.webapi import build_webapi_application
from domovoy.core.services.webapi.openapi import OPENAPI_PATH, OPERATIONS, registered_operations

TOKEN = "openapi-test-token-0123456789"


def _resources() -> DomovoyServiceResources:
    return DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
        get_engine_info=lambda: (1.0, True),
        invoke_webhook=AsyncMock(return_value=(200, "{}")),
    )


def _config(*, everything: bool) -> WebApiConfig:
    return WebApiConfig(
        auth_token=TOKEN,
        graphql=GraphQLConfig(enabled=everything, auth_required=True),
        webhooks=WebhooksConfig(enabled=everything, auth_required=True),
        mcp=McpConfig(enabled=everything, auth_required=True, auth_token=TOKEN if everything else None),
        log_stream=LogStreamConfig(enabled=everything),
        dashboard=DashboardConfig(enabled=everything),
        metrics=MetricsConfig(enabled=everything),
    )


def _app(*, everything: bool = True):
    with patch("domovoy.core.services.webapi.get_ring_buffer_handler", return_value=RingBufferHandler()):
        return build_webapi_application(_resources(), _config(everything=everything))


async def test_get_serves_the_document_without_credentials() -> None:
    async with TestClient(TestServer(_app())) as client:
        resp = await client.get(OPENAPI_PATH, allow_redirects=False)
        assert resp.status == 200
        assert resp.content_type == "application/json"
        assert resp.headers["Cache-Control"] == "public, max-age=300"
        document = await resp.json()
        assert re.fullmatch(r"3\.\d+\.\d+", document["openapi"])
        assert "/healthz" in document["paths"]
        assert set(document["paths"]["/graphql"]) == {"get", "post"}
        assert set(document["paths"]["/mcp"]) == {"get", "post", "delete"}
        assert "/" not in document["paths"]
        assert OPENAPI_PATH not in document["paths"]
        text = await resp.text()
        assert TOKEN not in text
        assert '"example' not in text


async def test_head_is_public() -> None:
    async with TestClient(TestServer(_app())) as client:
        resp = await client.head(OPENAPI_PATH)
        assert resp.status == 200
        assert resp.content_type == "application/json"
        assert await resp.read() == b""


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_other_methods_are_rejected(method: str) -> None:
    async with TestClient(TestServer(_app())) as client:
        resp = await client.request(method, OPENAPI_PATH)
        assert resp.status == 405


@pytest.mark.parametrize(
    "path",
    [
        "/.well-known/openapi.json/",
        "/.well-known/openapi",
        "/.well-known/openapi.jsonx",
        "/apps/.well-known/openapi.json",
        "/docs",
        "/redoc",
        "/openapi.json",
        "/api/openapi.json",
    ],
)
async def test_nearby_paths_do_not_serve_the_document(path: str) -> None:
    async with TestClient(TestServer(_app())) as client:
        resp = await client.get(path, allow_redirects=False)
        assert '"openapi"' not in await resp.text()


async def test_protected_routes_still_require_auth() -> None:
    async with TestClient(TestServer(_app())) as client:
        assert (await client.post("/graphql", json={"query": "{ __typename }"})).status == 401
        assert (await client.post("/apps/app1/hook", json={})).status == 401


async def test_every_registered_route_is_documented() -> None:
    app = _app()
    registered = registered_operations(app)
    assert len(registered) >= 9
    for operation in registered:
        assert operation in OPERATIONS, operation
    # Nothing documented that the fully enabled server does not register.
    assert set(OPERATIONS) == set(registered)


async def test_document_lists_only_enabled_parts() -> None:
    async with TestClient(TestServer(_app(everything=False))) as client:
        document = await (await client.get(OPENAPI_PATH)).json()
        assert set(document["paths"]) == {"/healthz"}
