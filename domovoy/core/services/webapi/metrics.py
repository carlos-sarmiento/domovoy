"""Prometheus-style metrics endpoint for Domovoy.

Provides an unauthenticated GET /metrics endpoint rendering app status,
callback invocation and error counts, reload statistics, uptime, and other
metrics in Prometheus text format (RFC 1945 text exposition format).

No client library is used; metrics are hand-rendered as TYPE/HELP comments
followed by metric lines. Output is line-buffered and optimized for scraper
efficiency.

Example output:

    # HELP domovoy_app_count Total number of registered apps.
    # TYPE domovoy_app_count gauge
    domovoy_app_count 12

    # HELP domovoy_app_running Apps in RUNNING state.
    # TYPE domovoy_app_running gauge
    domovoy_app_running 11

    # HELP domovoy_app_failed Apps in FAILED state.
    # TYPE domovoy_app_failed gauge
    domovoy_app_failed 1

    # HELP domovoy_callback_invocations_total Total callback invocations across all apps.
    # TYPE domovoy_callback_invocations_total counter
    domovoy_callback_invocations_total 1247

    # HELP domovoy_callback_errors_total Total callback errors across all apps.
    # TYPE domovoy_callback_errors_total counter
    domovoy_callback_errors_total 3

    # HELP domovoy_engine_uptime_seconds Engine uptime in seconds.
    # TYPE domovoy_engine_uptime_seconds gauge
    domovoy_engine_uptime_seconds 3600.5

    # HELP domovoy_reloads_total Total number of hot reloads.
    # TYPE domovoy_reloads_total counter
    domovoy_reloads_total 5

    # HELP domovoy_hass_connected Home Assistant connection state.
    # TYPE domovoy_hass_connected gauge
    domovoy_hass_connected 1

Authentication: Metrics are intentionally unauthenticated (like /healthz) to allow
scraper convenience. Do not expose secrets in metric labels or values.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from aiohttp import web

from domovoy.core.app_infra import AppStatus, AppWrapper


async def metrics_handler(
    get_all_apps_by_name: Callable[[], Awaitable[dict[str, AppWrapper]]],
    get_engine_info: Callable[[], tuple[float, bool | None]] | None,
    get_reload_count: Callable[[], int] | None,
) -> web.Response:
    """Handle GET /metrics requests.

    Args:
        get_all_apps_by_name: Async callable returning dict of app wrappers
        get_engine_info: Optional callable returning (uptime_s, hass_connected)
        get_reload_count: Optional callable returning the reload counter

    Returns:
        web.Response with Prometheus text exposition format body.

    """
    apps = await get_all_apps_by_name()

    # Count apps by status and tally callback stats
    running_count = 0
    failed_count = 0
    total_invocations = 0
    total_errors = 0
    loop_blocks = 0
    loop_blocked_seconds = 0.0

    for app in apps.values():
        loop_blocks += app.event_loop_blocks
        loop_blocked_seconds += app.event_loop_blocked_seconds
        if app.status == AppStatus.RUNNING:
            running_count += 1
        elif app.status == AppStatus.FAILED:
            failed_count += 1

        # Sum callback stats from all registrations (scheduler, event, and webhook)
        for registrations_dict in (
            app.scheduler_callbacks,
            app.event_callbacks,
            app.webhook_callbacks,
            app.mqtt_callbacks,
        ):
            for registration in registrations_dict.values():
                total_invocations += registration.times_called
                if registration.last_error_datetime is not None:
                    # Count errors as number of times this callback has errored.
                    # A simple heuristic: if last_error_datetime exists, we know it errored
                    # at least once. For a more precise count, we'd need explicit error tracking
                    # in CallbackRegistration (callback history adds this).
                    # For now, count errors indirectly: if times_called > 0 and last_error exists,
                    # assume at least 1 error. This is conservative.
                    total_errors += 1

    total_count = len(apps)

    # Get engine info
    uptime_s = 0.0
    hass_connected: bool | None = None
    if get_engine_info is not None:
        uptime_s, hass_connected = get_engine_info()

    # Get reload count
    reload_count = 0
    if get_reload_count is not None:
        reload_count = get_reload_count()

    # Build metrics in Prometheus text format
    lines: list[str] = []

    # App count metrics
    lines.append("# HELP domovoy_app_count Total number of registered apps.")
    lines.append("# TYPE domovoy_app_count gauge")
    lines.append(f"domovoy_app_count {total_count}")
    lines.append("")

    lines.append("# HELP domovoy_app_running Apps in RUNNING state.")
    lines.append("# TYPE domovoy_app_running gauge")
    lines.append(f"domovoy_app_running {running_count}")
    lines.append("")

    lines.append("# HELP domovoy_app_failed Apps in FAILED state.")
    lines.append("# TYPE domovoy_app_failed gauge")
    lines.append(f"domovoy_app_failed {failed_count}")
    lines.append("")

    # Callback metrics
    lines.append("# HELP domovoy_callback_invocations_total Total callback invocations across all apps.")
    lines.append("# TYPE domovoy_callback_invocations_total counter")
    lines.append(f"domovoy_callback_invocations_total {total_invocations}")
    lines.append("")

    lines.append("# HELP domovoy_callback_errors_total Total callback errors across all apps.")
    lines.append("# TYPE domovoy_callback_errors_total counter")
    lines.append(f"domovoy_callback_errors_total {total_errors}")
    lines.append("")

    # Event-loop stalls attributed to apps
    lines.append("# HELP domovoy_event_loop_blocks_total Event-loop stalls attributed to running apps.")
    lines.append("# TYPE domovoy_event_loop_blocks_total counter")
    lines.append(f"domovoy_event_loop_blocks_total {loop_blocks}")
    lines.append("")

    lines.append(
        "# HELP domovoy_event_loop_blocked_seconds_total Seconds of event-loop stall attributed to running apps.",
    )
    lines.append("# TYPE domovoy_event_loop_blocked_seconds_total counter")
    lines.append(f"domovoy_event_loop_blocked_seconds_total {loop_blocked_seconds:.3f}")
    lines.append("")

    # Engine uptime
    lines.append("# HELP domovoy_engine_uptime_seconds Engine uptime in seconds.")
    lines.append("# TYPE domovoy_engine_uptime_seconds gauge")
    lines.append(f"domovoy_engine_uptime_seconds {uptime_s:.2f}")
    lines.append("")

    # Hot reload counter
    lines.append("# HELP domovoy_reloads_total Total number of hot reloads.")
    lines.append("# TYPE domovoy_reloads_total counter")
    lines.append(f"domovoy_reloads_total {reload_count}")
    lines.append("")

    # HA connection state
    if hass_connected is not None:
        lines.append("# HELP domovoy_hass_connected Home Assistant connection state (1 = connected, 0 = disconnected).")
        lines.append("# TYPE domovoy_hass_connected gauge")
        hass_value = 1 if hass_connected else 0
        lines.append(f"domovoy_hass_connected {hass_value}")
    else:
        lines.append("# HELP domovoy_hass_connected Home Assistant connection state (null if HA not configured).")
        lines.append("# TYPE domovoy_hass_connected gauge")

    # Join with newlines and add trailing newline (Prometheus format)
    body = "\n".join(lines)
    if body and not body.endswith("\n"):
        body += "\n"

    return web.Response(
        status=200,
        content_type="text/plain; version=0.0.4",
        text=body,
    )
