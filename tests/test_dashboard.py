"""Tests for built-in single-page web dashboard.

Coverage:
  - Disabled by default: GET / returns 404 (route not mounted)
  - Enabled: GET / serves the dashboard HTML, GET /static/htmx.min.js serves
    the vendored asset — both unauthenticated (no bearer required)
  - restartApp GraphQL mutation works and rides the authenticated GraphQL gate
  - Route parity regression: webhook / GraphQL / MCP routes behave identically
    whether the dashboard is enabled or disabled (blast-radius guard)
  - Config validation: dashboard requires graphql enabled
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from domovoy.core.app_infra import AppActionResult, AppStatus, AppWrapper
from domovoy.core.configuration import (
    DashboardConfig,
    GraphQLConfig,
    McpConfig,
    WebApiConfig,
    WebhooksConfig,
)
from domovoy.core.logging.ring_buffer_handler import RingBufferHandler
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.core.services.webapi import build_webapi_application
from domovoy.core.services.webapi.dashboard import DASHBOARD_PATH, HTMX_PATH
from domovoy.plugins.servents import ServentsPlugin

TOKEN = "dashboard-test-token"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_wrapper(*, status: AppStatus = AppStatus.RUNNING, app_name: str = "app1") -> AppWrapper:
    return AppWrapper(
        config=MagicMock(),
        app_name=app_name,
        filepath="/apps/test_apps.py",
        module_name="test_apps",
        class_name="TestApp",
        status=status,
        logging_config_name="test",
        app_name_for_logs=f"TestApp.{app_name}",
    )


def _make_resources(
    *,
    apps: dict[str, AppWrapper] | None = None,
    restart_app: Any = None,
) -> DomovoyServiceResources:
    return DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value=apps or {}),
        get_engine_info=lambda: (12.3, True),
        restart_app=restart_app,
        invoke_webhook=AsyncMock(return_value=(200, "{}")),
    )


def _config(
    *,
    dashboard_enabled: bool,
    graphql_enabled: bool = True,
    webhooks_enabled: bool = True,
    mcp_enabled: bool = False,
) -> WebApiConfig:
    return WebApiConfig(
        auth_token=TOKEN,
        graphql=GraphQLConfig(enabled=graphql_enabled, auth_required=True),
        webhooks=WebhooksConfig(enabled=webhooks_enabled, auth_required=True),
        mcp=McpConfig(enabled=mcp_enabled, auth_required=True, auth_token=TOKEN if mcp_enabled else None),
        dashboard=DashboardConfig(enabled=dashboard_enabled),
    )


def _build_app(config: WebApiConfig, resources: DomovoyServiceResources | None = None):
    res = resources or _make_resources()
    ring_buffer = RingBufferHandler()
    with patch("domovoy.core.services.webapi.get_ring_buffer_handler", return_value=ring_buffer):
        return build_webapi_application(res, config)


# ---------------------------------------------------------------------------
# Disabled-by-default behavior
# ---------------------------------------------------------------------------


async def test_dashboard_disabled_by_default_returns_404() -> None:
    """With dashboard disabled, GET / is not mounted (404) and htmx asset 404s."""
    app = _build_app(_config(dashboard_enabled=False))
    async with TestClient(TestServer(app)) as client:
        root = await client.get(DASHBOARD_PATH)
        assert root.status == 404
        asset = await client.get(HTMX_PATH)
        assert asset.status == 404


async def test_dashboard_config_default_is_disabled() -> None:
    assert DashboardConfig().enabled is False
    assert WebApiConfig(auth_token=TOKEN).dashboard.enabled is False


# ---------------------------------------------------------------------------
# Enabled behavior — static, unauthenticated
# ---------------------------------------------------------------------------


async def test_dashboard_enabled_serves_html_unauthenticated() -> None:
    """GET / serves the dashboard HTML with no Authorization header required."""
    app = _build_app(_config(dashboard_enabled=True))
    async with TestClient(TestServer(app)) as client:
        resp = await client.get(DASHBOARD_PATH)  # no auth header
        assert resp.status == 200
        assert resp.content_type == "text/html"
        text = await resp.text()
        assert "<title>Domovoy</title>" in text
        # The page loads the vendored htmx asset from our own route, not a CDN.
        assert 'src="/static/htmx.min.js"' in text


async def test_dashboard_serves_htmx_asset_unauthenticated() -> None:
    """GET /static/htmx.min.js serves the vendored JS with no auth required."""
    app = _build_app(_config(dashboard_enabled=True))
    async with TestClient(TestServer(app)) as client:
        resp = await client.get(HTMX_PATH)  # no auth header
        assert resp.status == 200
        assert "javascript" in resp.content_type
        body = await resp.text()
        assert "htmx" in body


async def test_dashboard_html_contains_no_secrets() -> None:
    """The static page must not embed the token or any engine data."""
    app = _build_app(_config(dashboard_enabled=True))
    async with TestClient(TestServer(app)) as client:
        resp = await client.get(DASHBOARD_PATH)
        text = await resp.text()
        assert TOKEN not in text


async def test_dashboard_client_allows_optional_graphql_token() -> None:
    """The browser client may connect without a stored bearer token."""
    app = _build_app(_config(dashboard_enabled=True))
    async with TestClient(TestServer(app)) as client:
        resp = await client.get(DASHBOARD_PATH)
        text = await resp.text()
        assert 'const headers = {"Content-Type": "application/json"};' in text
        assert 'if (token) headers.Authorization = "Bearer " + token;' in text
        assert 'if (!token) { showTokenPrompt(); throw new Error("no-token"); }' not in text
        assert "if (!getToken()) showTokenPrompt();" not in text
        assert "Leave blank when GraphQL auth is disabled." in text


async def test_dashboard_includes_servent_registration_view() -> None:
    """The dashboard requests and renders per-app ServEnt registration status."""
    app = _build_app(_config(dashboard_enabled=True))
    async with TestClient(TestServer(app)) as client:
        resp = await client.get(DASHBOARD_PATH)
        text = await resp.text()
        assert "serventEntities" in text
        assert "registrationStatus" in text
        assert "ServEnt entities" in text
        assert "registered in Home Assistant" in text


async def test_graphql_servent_inventory_exposes_registration_status() -> None:
    """Dashboard registration fields are backed by the real GraphQL schema."""
    wrapper = _make_wrapper()
    servents_plugin = MagicMock(spec=ServentsPlugin)
    servents_plugin.list_entities.return_value = [
        {
            "servent_id": "app1-temperature",
            "entity_type": "sensor",
            "name": "Temperature",
            "device_id": "app1",
            "entity_id": "sensor.app1_temperature",
            "is_registered": True,
            "is_disabled": False,
            "registration_status": "registered",
        },
    ]
    wrapper.plugins[ServentsPlugin] = {"servents": servents_plugin}
    resources = _make_resources(apps={"app1": wrapper})
    app = _build_app(_config(dashboard_enabled=True), resources)

    async with TestClient(TestServer(app)) as client:
        resp = await _gql(
            client,
            """
            query {
              applications {
                serventEntities {
                  count
                  nodes {
                    serventId
                    entityId
                    isRegistered
                    isDisabled
                    registrationStatus
                  }
                }
              }
            }
            """,
        )
        payload = await resp.json()

    inventory = payload["data"]["applications"][0]["serventEntities"]
    assert inventory["count"] == 1
    assert inventory["nodes"][0] == {
        "serventId": "app1-temperature",
        "entityId": "sensor.app1_temperature",
        "isRegistered": True,
        "isDisabled": False,
        "registrationStatus": "registered",
    }


# ---------------------------------------------------------------------------
# restartApp mutation
# ---------------------------------------------------------------------------


async def _gql(client: TestClient, query: str, *, token: str | None = TOKEN, variables: dict | None = None):
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return await client.post(
        "/graphql",
        data=json.dumps({"query": query, "variables": variables or {}}),
        headers={**headers, "Content-Type": "application/json"},
    )


async def test_restart_app_mutation_success() -> None:
    """RestartApp calls the engine restart and reports success + resulting status."""
    restart = AsyncMock(return_value=AppActionResult(success=True, message="App 'app1' restarted"))
    apps = {"app1": _make_wrapper(status=AppStatus.RUNNING, app_name="app1")}
    resources = _make_resources(apps=apps, restart_app=restart)
    app = _build_app(_config(dashboard_enabled=True), resources)
    async with TestClient(TestServer(app)) as client:
        resp = await _gql(
            client,
            'mutation { restartApp(appName: "app1") { success message appName status } }',
        )
        assert resp.status == 200
        data = (await resp.json())["data"]["restartApp"]
        assert data["success"] is True
        assert data["appName"] == "app1"
        assert "restarted" in data["message"]
        assert data["status"] == str(AppStatus.RUNNING)
    restart.assert_awaited_once_with("app1")


async def test_restart_app_mutation_reports_failure() -> None:
    """When the engine restart fails, the mutation reports success=false."""
    restart = AsyncMock(return_value=AppActionResult(success=False, message="App 'x' not found"))
    resources = _make_resources(apps={}, restart_app=restart)
    app = _build_app(_config(dashboard_enabled=True), resources)
    async with TestClient(TestServer(app)) as client:
        resp = await _gql(client, 'mutation { restartApp(appName: "x") { success message } }')
        data = (await resp.json())["data"]["restartApp"]
        assert data["success"] is False
        assert "not found" in data["message"]


async def test_restart_app_mutation_requires_auth() -> None:
    """RestartApp rides the authenticated GraphQL gate: no token -> 401."""
    restart = AsyncMock(return_value=AppActionResult(success=True, message="ok"))
    resources = _make_resources(apps={"app1": _make_wrapper()}, restart_app=restart)
    app = _build_app(_config(dashboard_enabled=True), resources)
    async with TestClient(TestServer(app)) as client:
        resp = await _gql(client, 'mutation { restartApp(appName: "app1") { success } }', token=None)
        assert resp.status == 401
    restart.assert_not_awaited()


async def test_restart_app_disabled_when_callable_missing() -> None:
    """No restart_app callable wired -> mutation reports disabled, does not crash."""
    resources = _make_resources(apps={"app1": _make_wrapper()}, restart_app=None)
    app = _build_app(_config(dashboard_enabled=True), resources)
    async with TestClient(TestServer(app)) as client:
        resp = await _gql(client, 'mutation { restartApp(appName: "app1") { success message } }')
        data = (await resp.json())["data"]["restartApp"]
        assert data["success"] is False
        assert "disabled" in data["message"].lower()


# ---------------------------------------------------------------------------
# Route parity regression (blast-radius guard)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dashboard_enabled", [False, True])
async def test_route_parity_graphql(dashboard_enabled: bool) -> None:  # noqa: FBT001
    """GraphQL behaves identically with the dashboard enabled or disabled."""
    resources = _make_resources(apps={"app1": _make_wrapper()})
    app = _build_app(_config(dashboard_enabled=dashboard_enabled), resources)
    async with TestClient(TestServer(app)) as client:
        # No token -> 401 regardless of dashboard
        unauth = await _gql(client, "{ applications { appName } }", token=None)
        assert unauth.status == 401
        # With token -> 200 regardless of dashboard
        auth = await _gql(client, "{ applications { appName } }")
        assert auth.status == 200
        assert (await auth.json())["data"]["applications"][0]["appName"] == "app1"


@pytest.mark.parametrize("dashboard_enabled", [False, True])
async def test_route_parity_webhook(dashboard_enabled: bool) -> None:  # noqa: FBT001
    """Webhook route auth + dispatch behave identically with dashboard on/off."""
    resources = _make_resources()
    app = _build_app(_config(dashboard_enabled=dashboard_enabled), resources)
    async with TestClient(TestServer(app)) as client:
        no_token = await client.post("/apps/app1/hook", json={})
        assert no_token.status == 401
        with_token = await client.post(
            "/apps/app1/hook",
            json={},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        assert with_token.status == 200


@pytest.mark.parametrize("dashboard_enabled", [False, True])
async def test_route_parity_mcp_mounted(dashboard_enabled: bool) -> None:  # noqa: FBT001
    """The /mcp route is mounted identically regardless of the dashboard."""
    resources = _make_resources(apps={"app1": _make_wrapper()})
    app = _build_app(_config(dashboard_enabled=dashboard_enabled, mcp_enabled=True), resources)
    async with TestClient(TestServer(app)) as client:
        # No token -> 401 on the MCP route in both configurations.
        resp = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert resp.status == 401


async def test_healthz_still_unauthenticated_with_dashboard() -> None:
    """/healthz stays unauthenticated and unaffected by the dashboard route."""
    app = _build_app(_config(dashboard_enabled=True))
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/healthz")
        assert resp.status == 200
        body = await resp.json()
        assert body["status"] in ("ok", "degraded")


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


def test_dashboard_requires_graphql_enabled() -> None:
    cfg = WebApiConfig(
        auth_token=TOKEN,
        graphql=GraphQLConfig(enabled=False),
        webhooks=WebhooksConfig(enabled=False),
        dashboard=DashboardConfig(enabled=True),
    )
    with pytest.raises(ValueError, match=r"dashboard\.enabled requires"):
        cfg.validate()


def test_dashboard_enabled_flips_server_enabled() -> None:
    cfg = WebApiConfig(
        auth_token=TOKEN,
        graphql=GraphQLConfig(enabled=True),
        webhooks=WebhooksConfig(enabled=False),
        dashboard=DashboardConfig(enabled=True),
    )
    assert cfg.server_enabled is True
