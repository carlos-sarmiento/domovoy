"""Tests for /healthz endpoint with engine info.

Tests verify:
  - /healthz returns 200 with JSON body
  - Status is "ok" when all apps running and HA connected
  - Status is "degraded" when any app failed or HA disconnected
  - Engine uptime is returned in seconds
  - Domovoy version is returned
  - HA connection state is accurate
  - Unauthenticated access is allowed
  - /graphql still requires auth while /healthz does not
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.core.services.webapi import build_webapi_application
from domovoy.core.services.webapi.healthz import healthz_handler

# ---------------------------------------------------------------------------
# Helper fixtures
# ---------------------------------------------------------------------------


def _body(response: web.Response) -> dict:
    """Parse the JSON body of a healthz response (asserts the body is present)."""
    assert response.text is not None
    return json.loads(response.text)


def _make_wrapper(*, status: AppStatus = AppStatus.RUNNING, app_name: str = "test_app") -> AppWrapper:
    """Create a mock AppWrapper with the given status."""
    return AppWrapper(
        config=MagicMock(),
        app_name=app_name,
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=status,
        logging_config_name="test",
        app_name_for_logs=f"TestApp.{app_name}",
    )


# ---------------------------------------------------------------------------
# Unit tests for healthz_handler
# ---------------------------------------------------------------------------


async def test_healthz_ok_with_running_apps_and_connected_ha() -> None:
    """Healthz returns 'ok' when all apps running and HA is connected."""
    running_app = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")

    async def get_all_apps() -> dict[str, AppWrapper]:
        return {"app1": running_app}

    def get_engine_info() -> tuple[float, bool | None]:
        return 123.45, True

    response = await healthz_handler(get_all_apps, get_engine_info)

    assert response.status == 200
    body = _body(response)
    assert body["status"] == "ok"
    assert body["uptime_s"] == 123.45
    assert body["version"] is not None
    assert body["hass_connected"] is True
    assert body["apps"]["running"] == 1
    assert body["apps"]["failed"] == 0
    assert body["apps"]["total"] == 1


async def test_healthz_degraded_with_failed_app() -> None:
    """Healthz returns 'degraded' when any app is FAILED."""
    running_app = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")
    failed_app = _make_wrapper(status=AppStatus.FAILED, app_name="app2")

    async def get_all_apps() -> dict[str, AppWrapper]:
        return {"app1": running_app, "app2": failed_app}

    def get_engine_info() -> tuple[float, bool | None]:
        return 50.0, True

    response = await healthz_handler(get_all_apps, get_engine_info)

    assert response.status == 200
    body = _body(response)
    assert body["status"] == "degraded"
    assert body["apps"]["running"] == 1
    assert body["apps"]["failed"] == 1
    assert body["apps"]["total"] == 2


async def test_healthz_degraded_when_ha_disconnected() -> None:
    """Healthz returns 'degraded' when HA is configured but disconnected."""
    running_app = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")

    async def get_all_apps() -> dict[str, AppWrapper]:
        return {"app1": running_app}

    def get_engine_info() -> tuple[float, bool | None]:
        return 100.0, False

    response = await healthz_handler(get_all_apps, get_engine_info)

    assert response.status == 200
    body = _body(response)
    assert body["status"] == "degraded"
    assert body["hass_connected"] is False


async def test_healthz_ok_when_ha_not_configured() -> None:
    """Healthz returns 'ok' even when HA is not configured (None)."""
    running_app = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")

    async def get_all_apps() -> dict[str, AppWrapper]:
        return {"app1": running_app}

    def get_engine_info() -> tuple[float, bool | None]:
        return 75.0, None

    response = await healthz_handler(get_all_apps, get_engine_info)

    assert response.status == 200
    body = _body(response)
    assert body["status"] == "ok"
    assert body["hass_connected"] is None


async def test_healthz_no_apps() -> None:
    """Healthz works correctly with zero apps."""

    async def get_all_apps() -> dict[str, AppWrapper]:
        return {}

    def get_engine_info() -> tuple[float, bool | None]:
        return 10.0, True

    response = await healthz_handler(get_all_apps, get_engine_info)

    assert response.status == 200
    body = _body(response)
    assert body["status"] == "ok"
    assert body["apps"]["total"] == 0
    assert body["apps"]["running"] == 0
    assert body["apps"]["failed"] == 0


async def test_healthz_get_engine_info_none() -> None:
    """Healthz handles get_engine_info being None (no engine access)."""

    async def get_all_apps() -> dict[str, AppWrapper]:
        return {}

    response = await healthz_handler(get_all_apps, None)

    assert response.status == 200
    body = _body(response)
    assert body["status"] == "ok"
    assert body["uptime_s"] == 0.0
    assert body["hass_connected"] is None


async def test_healthz_response_is_json() -> None:
    """Healthz response has correct content type."""

    async def get_all_apps() -> dict[str, AppWrapper]:
        return {}

    def get_engine_info() -> tuple[float, bool | None]:
        return 0.0, None

    response = await healthz_handler(get_all_apps, get_engine_info)

    assert response.content_type == "application/json"
    # Verify it's valid JSON by parsing it
    parsed = _body(response)
    assert isinstance(parsed, dict)


# ---------------------------------------------------------------------------
# Integration tests with full aiohttp app
# ---------------------------------------------------------------------------


class TestHealthzIntegration(AioHTTPTestCase):
    """Integration tests verifying /healthz route in full web app."""

    async def get_application(self) -> web.Application:
        """Create the test application with /healthz route."""
        running_app = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")

        async def get_all_apps() -> dict[str, AppWrapper]:
            return {"app1": running_app}

        def get_engine_info() -> tuple[float, bool | None]:
            return 42.5, True

        resources = DomovoyServiceResources(
            start_dependent_apps_callback=AsyncMock(),
            stop_dependent_apps_callback=AsyncMock(),
            get_all_apps_by_name=get_all_apps,
            get_engine_info=get_engine_info,
        )

        # Patch webapi_config to be minimal
        mock_config = MagicMock()
        mock_config.graphql.enabled = False
        mock_config.webhooks.enabled = False
        mock_config.mcp.enabled = False
        mock_config.cors_allowed_origins = []

        return build_webapi_application(resources, mock_config)

    async def test_healthz_unauthenticated_access(self) -> None:
        """GET /healthz is accessible without authentication."""
        resp = await self.client.request("GET", "/healthz")
        assert resp.status == 200
        body = await resp.json()
        assert body["status"] == "ok"

    async def test_healthz_contains_required_fields(self) -> None:
        """GET /healthz returns all required fields."""
        resp = await self.client.request("GET", "/healthz")
        body = await resp.json()

        required_fields = {"status", "uptime_s", "version", "hass_connected", "apps"}
        assert required_fields.issubset(body.keys())

        # Check app counts
        apps = body["apps"]
        assert "running" in apps
        assert "failed" in apps
        assert "total" in apps

    async def test_healthz_post_not_allowed(self) -> None:
        """POST /healthz is not allowed (only GET)."""
        resp = await self.client.request("POST", "/healthz")
        assert resp.status in (405, 404)  # Method Not Allowed or Not Found


class TestHealthzAuthBypass(AioHTTPTestCase):
    """Verify /healthz bypasses auth while /graphql still requires it."""

    async def get_application(self) -> web.Application:
        """Create app with auth on graphql but not healthz."""
        running_app = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")

        async def get_all_apps() -> dict[str, AppWrapper]:
            return {"app1": running_app}

        def get_engine_info() -> tuple[float, bool | None]:
            return 10.0, True

        resources = DomovoyServiceResources(
            start_dependent_apps_callback=AsyncMock(),
            stop_dependent_apps_callback=AsyncMock(),
            get_all_apps_by_name=get_all_apps,
            get_engine_info=get_engine_info,
            config={},
        )

        with patch("domovoy.core.services.webapi.get_ring_buffer_handler") as mock_ring:
            mock_ring.return_value.get_entries = MagicMock(return_value=[])

            mock_config = MagicMock()
            mock_config.graphql.enabled = True
            mock_config.graphql.auth_required = True
            mock_config.graphql.development_mode = False
            mock_config.graphql.max_depth = 10
            mock_config.graphql.max_fields = 100
            mock_config.graphql.max_aliases = 50
            mock_config.graphql.enable_shutdown_mutation = False
            mock_config.auth_token = "test-token"
            mock_config.webhooks.enabled = False
            mock_config.mcp.enabled = False
            mock_config.cors_allowed_origins = []

            with patch("domovoy.core.services.webapi.build_schema"):
                app = build_webapi_application(resources, mock_config)

        return app

    async def test_healthz_is_unauthenticated(self) -> None:
        """GET /healthz works without auth token."""
        resp = await self.client.request("GET", "/healthz")
        assert resp.status == 200

    async def test_graphql_requires_auth(self) -> None:
        """GET /graphql without auth is rejected."""
        resp = await self.client.request("GET", "/graphql")
        assert resp.status in (401, 403)  # Unauthorized or Forbidden


# ---------------------------------------------------------------------------
# Health status calculation tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("running_count", "failed_count", "hass_connected", "expected_status"),
    [
        (1, 0, True, "ok"),
        (1, 0, False, "degraded"),
        (1, 0, None, "ok"),
        (0, 0, True, "ok"),
        (0, 0, False, "degraded"),
        (0, 0, None, "ok"),
        (5, 0, True, "ok"),
        (5, 0, False, "degraded"),
        (4, 1, True, "degraded"),
        (4, 1, False, "degraded"),
        (0, 1, True, "degraded"),
        (0, 1, None, "degraded"),
    ],
)
async def test_health_status_matrix(
    *,
    running_count: int,
    failed_count: int,
    hass_connected: bool | None,
    expected_status: str,
) -> None:
    """Verify status calculation across combinations of app states and HA connection."""
    apps: dict[str, AppWrapper] = {}
    for i in range(running_count):
        apps[f"app_running_{i}"] = _make_wrapper(status=AppStatus.RUNNING, app_name=f"app_running_{i}")
    for i in range(failed_count):
        apps[f"app_failed_{i}"] = _make_wrapper(status=AppStatus.FAILED, app_name=f"app_failed_{i}")

    async def get_all_apps() -> dict[str, AppWrapper]:
        return apps

    def get_engine_info() -> tuple[float, bool | None]:
        return 0.0, hass_connected

    response = await healthz_handler(get_all_apps, get_engine_info)
    body = _body(response)

    assert body["status"] == expected_status, (
        f"Failed for running={running_count}, failed={failed_count}, "
        f"hass_connected={hass_connected}: "
        f"expected {expected_status}, got {body['status']}"
    )
