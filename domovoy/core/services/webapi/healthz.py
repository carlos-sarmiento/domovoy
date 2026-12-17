"""Health check endpoint for Domovoy.

Provides an unauthenticated GET /healthz endpoint returning JSON with:
  - status: "ok" or "degraded"
  - uptime_s: engine uptime in seconds
  - version: installed Domovoy package version
  - hass_connected: true/false/null (null if HA not configured)
  - apps: { running: N, failed: N, total: N }

Status is "degraded" when:
  - HA is configured but disconnected
  - Any app is in FAILED state

HTTP 200 is always returned (this is a liveness + info probe, not readiness).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from aiohttp import web

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.configuration import get_main_config


def get_domovoy_version() -> str:
    """Get the installed Domovoy package version, or a fallback if not available."""
    try:
        return version("domovoy")
    except PackageNotFoundError:
        return "unknown"


async def healthz_handler(
    get_all_apps_by_name: Callable[[], Awaitable[dict[str, AppWrapper]]],
    get_engine_info: Callable[[], tuple[float, bool | None]] | None,
) -> web.Response:
    """Handle GET /healthz requests.

    Args:
        get_all_apps_by_name: Async callable returning dict of app wrappers
        get_engine_info: Optional callable returning (uptime_s, hass_connected)

    """
    apps = await get_all_apps_by_name()

    # Count apps by status
    running_count = 0
    failed_count = 0
    for app in apps.values():
        if app.status == AppStatus.RUNNING:
            running_count += 1
        elif app.status == AppStatus.FAILED:
            failed_count += 1

    total_count = len(apps)

    # Get engine info
    uptime_s = 0.0
    hass_connected: bool | None = None
    if get_engine_info is not None:
        uptime_s, hass_connected = get_engine_info()

    # Determine overall status
    is_degraded = False
    if hass_connected is False:
        is_degraded = True
    if failed_count > 0:
        is_degraded = True

    status = "degraded" if is_degraded else "ok"

    # Expose dry_run so callers can tell a dry-run instance from live.
    dry_run = False
    try:
        dry_run = get_main_config().dry_run
    except Exception:  # noqa: S110 - config may not be set in tests; no useful logging here  # pylint: disable=broad-except
        pass

    body: dict[str, Any] = {
        "status": status,
        "uptime_s": uptime_s,
        "version": get_domovoy_version(),
        "hass_connected": hass_connected,
        "dry_run": dry_run,
        "apps": {
            "running": running_count,
            "failed": failed_count,
            "total": total_count,
        },
    }

    return web.Response(
        status=200,
        content_type="application/json",
        text=json.dumps(body),
    )
