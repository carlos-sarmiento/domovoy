"""Tests for the startup summary (StartupSummary and build_startup_summary)."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.core.app_infra import AppStatus
from domovoy.core.startup_summary import StartupSummary, _collect_webapi_endpoints, build_startup_summary


# ---------------------------------------------------------------------------
# StartupSummary.one_line() formatting
# ---------------------------------------------------------------------------


class TestStartupSummaryOneLine:
    def _summary(self, **kwargs: Any) -> StartupSummary:
        defaults = {
            "apps_running": 3,
            "apps_failed": 0,
            "hass_enabled": True,
            "hass_connected": True,
            "webapi_enabled": True,
            "webapi_address": "127.0.0.1",
            "webapi_port": 8081,
            "webapi_endpoints": ["healthz", "graphql", "webhooks"],
            "elapsed_s": 1.5,
        }
        defaults.update(kwargs)
        return StartupSummary(**defaults)

    def test_basic_happy_path(self) -> None:
        s = self._summary()
        line = s.one_line()
        assert "3 apps running" in line
        assert "0 failed" in line
        assert "HA connected" in line
        assert ":8081" in line
        assert "graphql" in line
        assert "webhooks" in line
        assert "took 1.5s" in line

    def test_singular_app_word(self) -> None:
        s = self._summary(apps_running=1, webapi_endpoints=["healthz"])
        line = s.one_line()
        assert "1 app running" in line
        assert "1 apps running" not in line

    def test_plural_zero_apps(self) -> None:
        s = self._summary(apps_running=0)
        line = s.one_line()
        assert "0 apps running" in line

    def test_failed_apps_shown(self) -> None:
        s = self._summary(apps_running=5, apps_failed=2)
        line = s.one_line()
        assert "5 apps running" in line
        assert "2 failed" in line

    def test_ha_not_configured(self) -> None:
        s = self._summary(hass_enabled=False, hass_connected=None)
        line = s.one_line()
        assert "HA not configured" in line
        assert "HA connected" not in line

    def test_ha_disconnected(self) -> None:
        s = self._summary(hass_enabled=True, hass_connected=False)
        line = s.one_line()
        assert "HA disconnected" in line

    def test_webapi_disabled(self) -> None:
        s = self._summary(webapi_enabled=False, webapi_endpoints=[])
        line = s.one_line()
        assert "webapi disabled" in line
        assert ":8081" not in line

    def test_webapi_healthz_only(self) -> None:
        s = self._summary(webapi_endpoints=["healthz"])
        line = s.one_line()
        # When only healthz is listed, it appears in the endpoint parenthetical
        assert "healthz" in line
        assert ":8081" in line

    def test_webapi_with_mcp(self) -> None:
        s = self._summary(webapi_endpoints=["healthz", "graphql", "mcp"])
        line = s.one_line()
        assert "mcp" in line
        assert "graphql" in line

    def test_timing_format(self) -> None:
        s = self._summary(elapsed_s=12.345)
        line = s.one_line()
        # Should show one decimal place
        assert "12.3s" in line

    def test_comma_separated_parts(self) -> None:
        s = self._summary()
        parts = s.one_line().split(", ")
        # Started:..., HA..., webapi..., took...
        assert len(parts) >= 4

    def test_started_prefix(self) -> None:
        s = self._summary()
        assert s.one_line().startswith("Started:")


# ---------------------------------------------------------------------------
# _collect_webapi_endpoints helper
# ---------------------------------------------------------------------------


class TestCollectWebApiEndpoints:
    def _make_config(
        self,
        *,
        graphql: bool = True,
        webhooks: bool = True,
        mcp: bool = False,
        log_stream: bool = False,
        dashboard: bool = False,
        server_enabled: bool = True,
        port: int = 8081,
        address: str = "127.0.0.1",
    ) -> MagicMock:
        cfg = MagicMock()
        cfg.webapi.server_enabled = server_enabled
        cfg.webapi.port = port
        cfg.webapi.address = address
        cfg.webapi.graphql.enabled = graphql
        cfg.webapi.webhooks.enabled = webhooks
        cfg.webapi.mcp.enabled = mcp
        cfg.webapi.log_stream.enabled = log_stream
        cfg.webapi.dashboard.enabled = dashboard
        return cfg

    def test_default_graphql_webhooks(self) -> None:
        cfg = self._make_config()
        eps = _collect_webapi_endpoints(cfg)
        assert "healthz" in eps
        assert "graphql" in eps
        assert "webhooks" in eps
        assert eps[0] == "healthz"  # healthz always first

    def test_server_disabled_returns_empty(self) -> None:
        cfg = self._make_config(server_enabled=False)
        assert _collect_webapi_endpoints(cfg) == []

    def test_mcp_included_when_enabled(self) -> None:
        cfg = self._make_config(mcp=True)
        eps = _collect_webapi_endpoints(cfg)
        assert "mcp" in eps

    def test_log_stream_included(self) -> None:
        cfg = self._make_config(log_stream=True)
        eps = _collect_webapi_endpoints(cfg)
        assert "log_stream" in eps

    def test_dashboard_included(self) -> None:
        cfg = self._make_config(dashboard=True)
        eps = _collect_webapi_endpoints(cfg)
        assert "dashboard" in eps

    def test_healthz_always_first(self) -> None:
        cfg = self._make_config(mcp=True, log_stream=True, dashboard=True)
        eps = _collect_webapi_endpoints(cfg)
        assert eps[0] == "healthz"

    def test_rest_alphabetically_sorted(self) -> None:
        cfg = self._make_config(mcp=True, log_stream=True)
        eps = _collect_webapi_endpoints(cfg)
        rest = eps[1:]
        assert rest == sorted(rest)

    def test_no_optional_features(self) -> None:
        cfg = self._make_config(graphql=False, webhooks=False)
        eps = _collect_webapi_endpoints(cfg)
        assert eps == ["healthz"]


# ---------------------------------------------------------------------------
# build_startup_summary integration (mocked engine + config)
# ---------------------------------------------------------------------------


def _make_engine_mock(
    *,
    running: list[str] | None = None,
    failed: list[str] | None = None,
    initializing: list[str] | None = None,
    hass_connected: bool | None = True,
    uptime: float = 1.0,
) -> MagicMock:
    """Return a minimal AppEngine mock."""
    engine = MagicMock()
    running = running or []
    failed = failed or []
    initializing = initializing or []

    stats = MagicMock()
    stats.apps_per_status = {
        AppStatus.CREATED: [],
        AppStatus.INITIALIZING: initializing,
        AppStatus.RUNNING: running,
        AppStatus.FAILED: failed,
        AppStatus.FINALIZING: [],
        AppStatus.TERMINATED: [],
    }
    engine.get_stats.return_value = stats
    engine.get_uptime_seconds.return_value = uptime

    hass_core = None if hass_connected is None else MagicMock()
    if hass_core is not None:
        hass_core.is_connected.return_value = hass_connected
    engine.get_hass_core.return_value = hass_core
    return engine


def _make_config_mock(
    *,
    hass_enabled: bool = True,
    server_enabled: bool = True,
    port: int = 8081,
    address: str = "127.0.0.1",
    graphql: bool = True,
    webhooks: bool = True,
    mcp: bool = False,
) -> MagicMock:
    cfg = MagicMock()
    cfg.hass_enabled = hass_enabled
    cfg.webapi.server_enabled = server_enabled
    cfg.webapi.port = port
    cfg.webapi.address = address
    cfg.webapi.graphql.enabled = graphql
    cfg.webapi.webhooks.enabled = webhooks
    cfg.webapi.mcp.enabled = mcp
    cfg.webapi.log_stream.enabled = False
    cfg.webapi.dashboard.enabled = False
    return cfg


class TestBuildStartupSummary:
    def test_happy_path_running_apps(self) -> None:
        engine = _make_engine_mock(running=["a", "b"], failed=[])
        cfg = _make_config_mock()
        summary = asyncio.run(build_startup_summary(engine, cfg))
        assert summary.apps_running == 2
        assert summary.apps_failed == 0
        assert summary.hass_connected is True

    def test_failed_app_counted(self) -> None:
        engine = _make_engine_mock(running=["a"], failed=["b"])
        cfg = _make_config_mock()
        summary = asyncio.run(build_startup_summary(engine, cfg))
        assert summary.apps_running == 1
        assert summary.apps_failed == 1

    def test_hass_not_configured(self) -> None:
        engine = _make_engine_mock(hass_connected=None)
        cfg = _make_config_mock(hass_enabled=False)
        summary = asyncio.run(build_startup_summary(engine, cfg))
        assert summary.hass_enabled is False
        assert summary.hass_connected is None

    def test_hass_disconnected(self) -> None:
        engine = _make_engine_mock(hass_connected=False)
        cfg = _make_config_mock()
        summary = asyncio.run(build_startup_summary(engine, cfg))
        assert summary.hass_connected is False

    def test_webapi_disabled(self) -> None:
        engine = _make_engine_mock()
        cfg = _make_config_mock(server_enabled=False)
        summary = asyncio.run(build_startup_summary(engine, cfg))
        assert summary.webapi_enabled is False
        assert summary.webapi_endpoints == []

    def test_webapi_port_and_address(self) -> None:
        engine = _make_engine_mock()
        cfg = _make_config_mock(port=9999, address="0.0.0.0")  # noqa: S104
        summary = asyncio.run(build_startup_summary(engine, cfg))
        assert summary.webapi_port == 9999
        assert summary.webapi_address == "0.0.0.0"  # noqa: S104

    def test_elapsed_seconds_from_engine(self) -> None:
        engine = _make_engine_mock(uptime=7.3)
        cfg = _make_config_mock()
        summary = asyncio.run(build_startup_summary(engine, cfg))
        assert abs(summary.elapsed_s - 7.3) < 0.01

    def test_waits_for_initializing_apps_to_settle(self) -> None:
        """If apps are still initializing, build_startup_summary polls until they settle."""
        engine = MagicMock()
        engine.get_uptime_seconds.return_value = 0.1
        engine.get_hass_core.return_value = None

        # First call: one app still initializing; second call: all done
        call_count = 0
        settled_stats = MagicMock()
        settled_stats.apps_per_status = {
            AppStatus.CREATED: [],
            AppStatus.INITIALIZING: [],
            AppStatus.RUNNING: ["a"],
            AppStatus.FAILED: [],
            AppStatus.FINALIZING: [],
            AppStatus.TERMINATED: [],
        }
        initializing_stats = MagicMock()
        initializing_stats.apps_per_status = {
            AppStatus.CREATED: [],
            AppStatus.INITIALIZING: ["a"],
            AppStatus.RUNNING: [],
            AppStatus.FAILED: [],
            AppStatus.FINALIZING: [],
            AppStatus.TERMINATED: [],
        }

        def _get_stats() -> MagicMock:
            nonlocal call_count
            call_count += 1
            return initializing_stats if call_count == 1 else settled_stats

        engine.get_stats.side_effect = _get_stats

        cfg = _make_config_mock(hass_enabled=False, server_enabled=False)
        summary = asyncio.run(build_startup_summary(engine, cfg, poll_interval=0.01))
        assert summary.apps_running == 1
        assert call_count >= 2  # polled at least once before settling

    def test_one_line_is_produced(self) -> None:
        engine = _make_engine_mock(running=["app1", "app2"])
        cfg = _make_config_mock()
        summary = asyncio.run(build_startup_summary(engine, cfg))
        line = summary.one_line()
        assert line.startswith("Started:")
        assert "2 apps running" in line
        assert "took" in line
