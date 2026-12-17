"""Startup diagnostics — one-line summary logged at engine startup completion.

The summary is emitted once, at the INFO level, after the engine has finished
loading all app files and waiting for their initial registrations to complete.
It answers the "what happened at startup?" question without requiring log grep.

Format:
    Started: 12 apps running, 1 failed (see above), HA connected, webapi on :8081 (graphql, webhooks, mcp), took 2.3s

When HA is not configured:
    Started: 3 apps running, 0 failed, HA not configured, webapi on :8081 (graphql), took 0.5s

When webapi is disabled:
    Started: 1 app running, 0 failed, HA connected, webapi disabled, took 0.1s
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from domovoy.core.configuration import MainConfig
    from domovoy.core.engine.engine import AppEngine


@dataclass
class StartupSummary:
    """Structured form of the startup summary.

    Attributes:
        apps_running: Number of apps in RUNNING status after startup.
        apps_failed: Number of apps in FAILED status after startup.
        hass_enabled: True if HA is configured, False otherwise.
        hass_connected: True if HA is connected, False if configured but not connected, None if not configured.
        webapi_enabled: True if the web API server is running.
        webapi_address: The bind address (e.g. "127.0.0.1").
        webapi_port: The port number.
        webapi_endpoints: Sorted list of enabled endpoint names (e.g. ["graphql", "mcp", "webhooks"]).
        elapsed_s: Seconds from engine construction to summary emission.

    """

    apps_running: int
    apps_failed: int
    hass_enabled: bool
    hass_connected: bool | None
    webapi_enabled: bool
    webapi_address: str
    webapi_port: int
    webapi_endpoints: list[str]
    elapsed_s: float

    def one_line(self) -> str:
        """Return the one-line startup summary for logging."""
        app_word = "app" if self.apps_running == 1 else "apps"
        parts: list[str] = [
            f"Started: {self.apps_running} {app_word} running, {self.apps_failed} failed",
        ]

        if not self.hass_enabled:
            parts.append("HA not configured")
        elif self.hass_connected:
            parts.append("HA connected")
        else:
            parts.append("HA disconnected")

        if not self.webapi_enabled:
            parts.append("webapi disabled")
        else:
            endpoint_str = ", ".join(self.webapi_endpoints) if self.webapi_endpoints else "healthz only"
            parts.append(f"webapi on :{self.webapi_port} ({endpoint_str})")

        parts.append(f"took {self.elapsed_s:.1f}s")

        return ", ".join(parts)


def _collect_webapi_endpoints(config: MainConfig) -> list[str]:
    """Return sorted list of enabled webapi endpoint names.

    Always includes 'healthz' when the server runs; then any optional endpoints
    that are enabled. The order in the output is canonical (alphabetical after
    healthz) so the summary string is stable across config permutations.
    """
    if not config.webapi.server_enabled:
        return []

    endpoints: list[str] = ["healthz"]
    webapi = config.webapi
    if webapi.graphql.enabled:
        endpoints.append("graphql")
    if webapi.webhooks.enabled:
        endpoints.append("webhooks")
    if webapi.log_stream.enabled:
        endpoints.append("log_stream")
    if webapi.mcp.enabled:
        endpoints.append("mcp")
    if webapi.dashboard.enabled:
        endpoints.append("dashboard")

    # Sort but keep healthz first
    rest = sorted(e for e in endpoints if e != "healthz")
    return ["healthz", *rest]


async def build_startup_summary(
    engine: AppEngine,
    config: MainConfig,
    *,
    poll_interval: float = 0.05,
) -> StartupSummary:
    """Collect startup diagnostics from the engine after initial app loading.

    Waits briefly (polling) for any apps still in CREATED or INITIALIZING
    states to settle, then snapshots the engine stats.

    Args:
        engine: The running AppEngine instance.
        config: The resolved MainConfig (for webapi/hass config).
        poll_interval: How long (seconds) to sleep between polls (default 0.05).

    Returns:
        A :class:`StartupSummary` with the snapshot at the moment all initial
        registrations have settled (or timed out after 30 s).

    """
    from domovoy.core.app_infra import AppStatus  # noqa: PLC0415

    max_wait = 30.0  # give up after 30 s even if some apps are still initializing

    waited = 0.0
    while waited < max_wait:
        stats = engine.get_stats()
        still_going = stats.apps_per_status.get(AppStatus.CREATED, []) + stats.apps_per_status.get(
            AppStatus.INITIALIZING, [],
        )
        if not still_going:
            break
        await asyncio.sleep(poll_interval)
        waited += poll_interval

    stats = engine.get_stats()
    n_running = len(stats.apps_per_status.get(AppStatus.RUNNING, []))
    n_failed = len(stats.apps_per_status.get(AppStatus.FAILED, []))

    hass_core = engine.get_hass_core()
    hass_connected: bool | None = None if hass_core is None else hass_core.is_connected()
    hass_enabled = config.hass_enabled
    elapsed_s = engine.get_uptime_seconds()

    webapi_enabled = config.webapi.server_enabled
    endpoints = _collect_webapi_endpoints(config)

    return StartupSummary(
        apps_running=n_running,
        apps_failed=n_failed,
        hass_enabled=hass_enabled,
        hass_connected=hass_connected,
        webapi_enabled=webapi_enabled,
        webapi_address=config.webapi.address,
        webapi_port=config.webapi.port,
        webapi_endpoints=endpoints,
        elapsed_s=elapsed_s,
    )
