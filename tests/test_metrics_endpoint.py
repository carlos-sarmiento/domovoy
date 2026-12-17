"""Tests for Prometheus-style /metrics endpoint."""

from __future__ import annotations

import datetime
from unittest.mock import MagicMock

from aiohttp import web

from domovoy.core.app_infra import (
    AppStatus,
    AppWrapper,
    EventCallbackRegistration,
    SchedulerCallbackRegistration,
    WebhookCallbackRegistration,
)
from domovoy.core.services.webapi.metrics import metrics_handler

# ---------------------------------------------------------------------------
# Helper fixtures (same fake-engine pattern as tests/test_healthz_endpoint.py)
# ---------------------------------------------------------------------------


def _body(response: web.Response) -> str:
    """Return the text body of a metrics response (asserts the body is present)."""
    assert response.text is not None
    return response.text


def _make_wrapper(*, status: AppStatus = AppStatus.RUNNING, app_name: str = "test_app") -> AppWrapper:
    """Create a real AppWrapper with the given status and empty callback registries."""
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


def _make_callback(
    *,
    callback_id: str,
    times_called: int = 0,
    errored: bool = False,
) -> SchedulerCallbackRegistration:
    """Create a real scheduler callback registration with the given stats."""
    return SchedulerCallbackRegistration(
        id=callback_id,
        callback=lambda: None,
        is_registered=True,
        times_called=times_called,
        last_error_datetime=datetime.datetime.now(tz=datetime.UTC) if errored else None,
        trigger=None,
        start=None,
    )


def _apps_getter(apps: dict[str, AppWrapper]):  # noqa: ANN202 - async closure factory
    async def get_all_apps_by_name() -> dict[str, AppWrapper]:
        return apps

    return get_all_apps_by_name


# ---------------------------------------------------------------------------
# Unit tests for metrics_handler
# ---------------------------------------------------------------------------


async def test_metrics_handler_basic() -> None:
    """Metrics output covers app counts, callback totals, uptime, reloads, and HA state."""
    app1 = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")
    app1.scheduler_callbacks = {
        "cb1": _make_callback(callback_id="cb1", times_called=10),
        "cb2": _make_callback(callback_id="cb2", times_called=5),
    }

    app2 = _make_wrapper(status=AppStatus.RUNNING, app_name="app2")
    app2.scheduler_callbacks = {
        "cb3": _make_callback(callback_id="cb3", times_called=3),
    }

    app3 = _make_wrapper(status=AppStatus.FAILED, app_name="app3")
    app3.scheduler_callbacks = {
        "cb4": _make_callback(callback_id="cb4", times_called=1, errored=True),
    }

    def get_engine_info() -> tuple[float, bool | None]:
        return (3600.5, True)

    def get_reload_count() -> int:
        return 5

    response = await metrics_handler(
        _apps_getter({"app1": app1, "app2": app2, "app3": app3}),
        get_engine_info,
        get_reload_count,
    )

    assert response.status == 200
    assert response.content_type.startswith("text/plain")

    body = _body(response)
    assert "domovoy_app_count 3" in body
    assert "domovoy_app_running 2" in body
    assert "domovoy_app_failed 1" in body
    assert "domovoy_callback_invocations_total 19" in body  # 10 + 5 + 3 + 1
    assert "domovoy_callback_errors_total 1" in body
    assert "domovoy_engine_uptime_seconds 3600.50" in body
    assert "domovoy_reloads_total 5" in body
    assert "domovoy_hass_connected 1" in body
    assert "# TYPE domovoy_app_count gauge" in body
    assert "# TYPE domovoy_callback_invocations_total counter" in body


async def test_metrics_handler_no_hass() -> None:
    """When HA is not configured (hass_connected=None), no value line is emitted."""
    app1 = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")

    def get_engine_info() -> tuple[float, bool | None]:
        return (0.0, None)

    def get_reload_count() -> int:
        return 0

    response = await metrics_handler(_apps_getter({"app1": app1}), get_engine_info, get_reload_count)

    body = _body(response)
    assert "domovoy_hass_connected" in body  # HELP/TYPE lines present
    assert "domovoy_hass_connected 1" not in body
    assert "domovoy_hass_connected 0" not in body


async def test_metrics_handler_hass_disconnected() -> None:
    """HA disconnected renders as gauge value 0."""
    app1 = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")

    def get_engine_info() -> tuple[float, bool | None]:
        return (100.0, False)

    def get_reload_count() -> int:
        return 1

    response = await metrics_handler(_apps_getter({"app1": app1}), get_engine_info, get_reload_count)

    body = _body(response)
    assert "domovoy_hass_connected 0" in body


async def test_metrics_handler_empty_registry() -> None:
    """Metrics work with no apps registered."""

    def get_engine_info() -> tuple[float, bool | None]:
        return (0.0, None)

    def get_reload_count() -> int:
        return 0

    response = await metrics_handler(_apps_getter({}), get_engine_info, get_reload_count)

    body = _body(response)
    assert "domovoy_app_count 0" in body
    assert "domovoy_app_running 0" in body
    assert "domovoy_app_failed 0" in body
    assert "domovoy_callback_invocations_total 0" in body
    assert "domovoy_callback_errors_total 0" in body


async def test_metrics_handler_multiple_errors() -> None:
    """Multiple errored callbacks are each counted; invocations sum across all."""
    app1 = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")
    app1.scheduler_callbacks = {
        "cb1": _make_callback(callback_id="cb1", times_called=10, errored=True),
        "cb2": _make_callback(callback_id="cb2", times_called=5, errored=True),
        "cb3": _make_callback(callback_id="cb3", times_called=2),
    }

    def get_engine_info() -> tuple[float, bool | None]:
        return (0.0, None)

    def get_reload_count() -> int:
        return 0

    response = await metrics_handler(_apps_getter({"app1": app1}), get_engine_info, get_reload_count)

    body = _body(response)
    # Two callbacks have last_error_datetime set
    assert "domovoy_callback_errors_total 2" in body
    # All invocations counted
    assert "domovoy_callback_invocations_total 17" in body  # 10 + 5 + 2


async def test_metrics_format_is_prometheus() -> None:
    """Output follows Prometheus text exposition format (HELP/TYPE before values)."""
    app1 = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")

    def get_engine_info() -> tuple[float, bool | None]:
        return (0.0, True)

    def get_reload_count() -> int:
        return 0

    response = await metrics_handler(_apps_getter({"app1": app1}), get_engine_info, get_reload_count)

    body = _body(response)
    lines = body.split("\n")

    # All non-empty lines are either comments or "name value" pairs
    for line in lines:
        if line.strip():
            assert line.startswith("#") or " " in line, f"Invalid metric line: {line}"

    # Should end with newline
    assert body.endswith("\n")

    # Check HELP and TYPE comments come before values
    for metric_name in ["domovoy_app_count", "domovoy_app_running", "domovoy_app_failed"]:
        help_line = f"# HELP {metric_name}"
        type_line = f"# TYPE {metric_name}"
        help_idx = next((i for i, line in enumerate(lines) if help_line in line), -1)
        type_idx = next((i for i, line in enumerate(lines) if type_line in line), -1)
        metric_idx = next((i for i, line in enumerate(lines) if line.startswith(metric_name + " ")), -1)

        assert help_idx >= 0, f"Missing HELP comment for {metric_name}"
        assert type_idx >= 0, f"Missing TYPE comment for {metric_name}"
        assert metric_idx > type_idx, f"Metric {metric_name} comes before its TYPE comment"


async def test_metrics_handler_uptime_precision() -> None:
    """Uptime is formatted with 2 decimal places."""
    app1 = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")

    def get_engine_info() -> tuple[float, bool | None]:
        return (3661.123, True)

    def get_reload_count() -> int:
        return 0

    response = await metrics_handler(_apps_getter({"app1": app1}), get_engine_info, get_reload_count)

    body = _body(response)
    assert "domovoy_engine_uptime_seconds 3661.12" in body


async def test_metrics_handler_none_resources() -> None:
    """The engine-info and reload-count callables may be None; defaults render as zeros."""
    app1 = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")

    response = await metrics_handler(_apps_getter({"app1": app1}), None, None)

    assert response.status == 200
    body = _body(response)
    # Should still have basic app counts
    assert "domovoy_app_count 1" in body
    assert "domovoy_app_running 1" in body
    # Should have zeros for metrics without resources
    assert "domovoy_engine_uptime_seconds 0.00" in body
    assert "domovoy_reloads_total 0" in body


async def test_metrics_counts_event_and_webhook_registries() -> None:
    """Invocations from all three registries (scheduler, event, webhook) are summed."""
    app1 = _make_wrapper(status=AppStatus.RUNNING, app_name="app1")
    app1.scheduler_callbacks = {
        "s1": _make_callback(callback_id="s1", times_called=1),
    }
    app1.event_callbacks = {
        "e1": EventCallbackRegistration(
            id="e1",
            callback=lambda: None,
            is_registered=True,
            times_called=2,
            events=["some_event"],
        ),
    }
    app1.webhook_callbacks = {
        "w1": WebhookCallbackRegistration(
            id="w1",
            callback=lambda: None,
            is_registered=True,
            times_called=4,
            webhook_path="hook",
            body_type=None,
            returns_response=False,
        ),
    }

    response = await metrics_handler(_apps_getter({"app1": app1}), None, None)

    body = _body(response)
    assert "domovoy_callback_invocations_total 7" in body  # 1 + 2 + 4
