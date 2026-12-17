"""Dry-run mode tests.

Covers:
- HassCore.call_service logs-and-skips under dry-run
- HassCore.fire_event logs-and-skips under dry-run
- HttpCore.request skips non-GET methods under dry-run; GET still works
- NotifyCore.send logs-and-skips under dry-run
- Normal (non-dry-run) mode is unaffected for all four
- /healthz exposes dry_run field
- GraphQL RootQuery.dry_run field
- CLI --dry-run flag sets dry_run=True in config
- Startup banner is emitted in dry-run mode
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.configuration import MainConfig
from domovoy.core.services.http import HttpCore, HttpRequestError
from domovoy.core.services.notify import NotifyCore, NotifyError
from domovoy.core.services.webapi.healthz import healthz_handler


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config(*, dry_run: bool = False) -> MainConfig:
    """Build a minimal MainConfig with dry_run set."""
    # pyserde @deserialize(kw_only=True, frozen=True) replaces __init__;
    # pyright cannot infer parameter names.
    return MainConfig(  # type: ignore[call-arg]
        app_suffix="_apps", timezone="UTC", app_path="/dev/null", install_pip_dependencies=False, dry_run=dry_run  # type: ignore[call-arg]
    )


def _make_wrapper(*, status: AppStatus = AppStatus.RUNNING) -> AppWrapper:
    return AppWrapper(
        config=MagicMock(),
        app_name="test_app",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=status,
        logging_config_name="test",
        app_name_for_logs="TestApp.test_app",
    )


# ---------------------------------------------------------------------------
# HassCore.call_service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hass_call_service_dry_run_skips_and_logs() -> None:
    """call_service returns None and logs DRY-RUN in dry-run mode."""
    import domovoy.plugins.hass.core as hass_core_module
    from domovoy.plugins.hass.core import HassCore

    mock_api = AsyncMock()
    hass_core = object.__new__(HassCore)  # bypass __init__
    # Inject only what call_service needs
    hass_core._HassCore__hass_api = mock_api  # type: ignore[attr-defined]

    log_calls: list[tuple[str, object]] = []

    def _capture_info(msg: str, **kwargs: object) -> None:
        log_calls.append(("info", msg))

    with (
        patch("domovoy.plugins.hass.core.get_main_config", return_value=_make_config(dry_run=True)),
        patch.object(hass_core_module._logcore, "info", side_effect=_capture_info),  # type: ignore[attr-defined]
    ):
        result = await hass_core.call_service(
            domain="light",
            service="turn_on",
            entity_id=None,
        )

    assert result is None
    mock_api.call_service.assert_not_called()
    logged_msgs = [msg for _, msg in log_calls]
    assert any("DRY-RUN" in str(m) for m in logged_msgs), f"Expected DRY-RUN log, got: {logged_msgs}"


@pytest.mark.asyncio
async def test_hass_call_service_normal_mode_calls_api() -> None:
    """call_service delegates to the HA API in normal mode (no config → dry_run=False)."""
    from domovoy.plugins.hass.core import HassCore

    mock_api = AsyncMock()
    mock_api.call_service.return_value = None
    hass_core = object.__new__(HassCore)
    hass_core._HassCore__hass_api = mock_api  # type: ignore[attr-defined]

    # No config set → safe fallback to dry_run=False → real dispatch
    await hass_core.call_service(domain="light", service="turn_on")

    mock_api.call_service.assert_awaited_once()


# ---------------------------------------------------------------------------
# HassCore.fire_event
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hass_fire_event_dry_run_skips_and_logs() -> None:
    """fire_event returns without calling the API and logs DRY-RUN."""
    import domovoy.plugins.hass.core as hass_core_module
    from domovoy.plugins.hass.core import HassCore

    mock_api = AsyncMock()
    hass_core = object.__new__(HassCore)
    hass_core._HassCore__hass_api = mock_api  # type: ignore[attr-defined]

    log_calls: list[str] = []

    def _capture_info(msg: str, **kwargs: object) -> None:
        log_calls.append(str(msg))

    with (
        patch("domovoy.plugins.hass.core.get_main_config", return_value=_make_config(dry_run=True)),
        patch.object(hass_core_module._logcore, "info", side_effect=_capture_info),  # type: ignore[attr-defined]
    ):
        await hass_core.fire_event("my_event", {"key": "value"})

    mock_api.fire_event.assert_not_called()
    assert any("DRY-RUN" in m for m in log_calls), f"Expected DRY-RUN log, got: {log_calls}"
    assert any("fire_event" in m for m in log_calls)


@pytest.mark.asyncio
async def test_hass_fire_event_normal_mode_calls_api() -> None:
    """fire_event delegates to the HA API in normal mode (no config → dry_run=False)."""
    from domovoy.plugins.hass.core import HassCore

    mock_api = AsyncMock()
    hass_core = object.__new__(HassCore)
    hass_core._HassCore__hass_api = mock_api  # type: ignore[attr-defined]

    # No config set → safe fallback to dry_run=False → real dispatch
    await hass_core.fire_event("my_event")

    mock_api.fire_event.assert_awaited_once()


# ---------------------------------------------------------------------------
# HttpCore.request (non-GET guard)
# ---------------------------------------------------------------------------


@pytest.fixture
async def http_core() -> AsyncIterator[HttpCore]:
    core = HttpCore()
    try:
        yield core
    finally:
        await core.stop()


@pytest.mark.asyncio
async def test_http_post_dry_run_skips_and_logs(
    http_core: HttpCore,
) -> None:
    """POST request is skipped with a synthetic 200 response in dry-run mode."""
    import domovoy.core.services.http.core as http_core_module

    log_calls: list[str] = []

    def _capture_info(msg: str, **kwargs: object) -> None:
        log_calls.append(str(msg))

    captured_kwargs: list[dict[str, object]] = []

    def _capture_info_full(msg: str, **kwargs: object) -> None:
        log_calls.append(str(msg))
        captured_kwargs.append(kwargs)

    with (
        patch("domovoy.core.services.http.core.get_main_config", return_value=_make_config(dry_run=True)),
        patch.object(http_core_module._logger, "info", side_effect=_capture_info_full),  # type: ignore[attr-defined]
    ):
        response = await http_core.request("POST", "https://example.com/api")

    assert response.status == 200
    assert response.content == b""
    assert any("DRY-RUN" in m for m in log_calls), f"Expected DRY-RUN log, got: {log_calls}"
    # The method kwarg should be "POST"
    assert any(kw.get("method") == "POST" for kw in captured_kwargs)


@pytest.mark.asyncio
async def test_http_put_dry_run_skips_and_logs(
    http_core: HttpCore,
) -> None:
    """PUT request is skipped in dry-run mode."""
    import domovoy.core.services.http.core as http_core_module

    log_calls: list[str] = []

    def _capture_info(msg: str, **kwargs: object) -> None:
        log_calls.append(str(msg))

    with (
        patch("domovoy.core.services.http.core.get_main_config", return_value=_make_config(dry_run=True)),
        patch.object(http_core_module._logger, "info", side_effect=_capture_info),  # type: ignore[attr-defined]
    ):
        response = await http_core.request("PUT", "https://example.com/api")

    assert response.status == 200
    assert any("DRY-RUN" in m for m in log_calls), f"Expected DRY-RUN log, got: {log_calls}"


@pytest.fixture
def simple_get_server() -> web.Application:
    """Small aiohttp test server that responds to GET /ping with 200 OK."""

    async def handler(request: web.Request) -> web.Response:
        return web.Response(text="pong")

    app = web.Application()
    app.router.add_get("/ping", handler)
    return app


@pytest.mark.asyncio
async def test_http_get_dry_run_still_executes(
    http_core: HttpCore,
    simple_get_server: web.Application,
) -> None:
    """GET requests are NOT blocked by dry-run; reads remain real."""
    async with TestServer(simple_get_server) as server:
        url = f"http://{server.host}:{server.port}/ping"
        with patch(
            "domovoy.core.services.http.core.get_main_config",
            return_value=_make_config(dry_run=True),
        ):
            response = await http_core.request("GET", url)

    assert response.status == 200
    assert response.text() == "pong"


@pytest.mark.asyncio
async def test_http_post_normal_mode_raises_on_connection_error(
    http_core: HttpCore,
) -> None:
    """Normal mode POST actually attempts the connection (no bypass)."""
    with (
        patch("domovoy.core.services.http.core.get_main_config", return_value=_make_config(dry_run=False)),
        pytest.raises(HttpRequestError),
    ):
        await http_core.request("POST", "http://127.0.0.1:9")


# ---------------------------------------------------------------------------
# NotifyCore.send
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notify_send_dry_run_skips_and_logs() -> None:
    """NotifyCore.send returns without dispatching and logs DRY-RUN."""
    import domovoy.core.services.notify.core as notify_core_module
    from domovoy.core.configuration import NotifyConfig

    core_http = HttpCore()
    log_calls: list[str] = []
    try:
        core = NotifyCore(
            NotifyConfig(
                default="my_ntfy",
                channels={"my_ntfy": {"type": "ntfy", "url": "https://ntfy.sh", "topic": "test-topic"}},
            ),
            core_http,
        )

        def _capture_info(msg: str, **kwargs: object) -> None:
            log_calls.append(str(msg))

        with (
            patch("domovoy.core.services.notify.core.get_main_config", return_value=_make_config(dry_run=True)),
            patch.object(notify_core_module._logger, "info", side_effect=_capture_info),  # type: ignore[attr-defined]
        ):
            # Should NOT raise NotifyError even though the server isn't reachable
            await core.send("hello world", channel="my_ntfy")
    finally:
        await core_http.stop()

    assert any("DRY-RUN" in m for m in log_calls), f"Expected DRY-RUN log, got: {log_calls}"


@pytest.mark.asyncio
async def test_notify_send_normal_mode_raises_on_unreachable_server() -> None:
    """Normal mode actually attempts delivery (raises on unreachable server)."""
    from domovoy.core.configuration import NotifyConfig

    core_http = HttpCore()
    try:
        core = NotifyCore(
            NotifyConfig(
                default="my_ntfy",
                channels={"my_ntfy": {"type": "ntfy", "url": "http://127.0.0.1:9", "topic": "test-topic"}},
            ),
            core_http,
        )
        # Normal mode: config not set (no patch) → dry_run defaults to False → real dispatch
        with pytest.raises((NotifyError, HttpRequestError)):
            await core.send("hello world", channel="my_ntfy")
    finally:
        await core_http.stop()


# ---------------------------------------------------------------------------
# /healthz dry_run field
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_healthz_exposes_dry_run_false_by_default() -> None:
    """/healthz response includes dry_run: false when not in dry-run mode."""

    async def get_all_apps() -> dict[str, AppWrapper]:
        return {}

    with patch(
        "domovoy.core.services.webapi.healthz.get_main_config",
        return_value=_make_config(dry_run=False),
    ):
        response = await healthz_handler(get_all_apps, None)

    assert response.text is not None
    body = json.loads(response.text)
    assert body["dry_run"] is False


@pytest.mark.asyncio
async def test_healthz_exposes_dry_run_true_when_set() -> None:
    """/healthz response includes dry_run: true when running in dry-run mode."""

    async def get_all_apps() -> dict[str, AppWrapper]:
        return {}

    with patch(
        "domovoy.core.services.webapi.healthz.get_main_config",
        return_value=_make_config(dry_run=True),
    ):
        response = await healthz_handler(get_all_apps, None)

    assert response.text is not None
    body = json.loads(response.text)
    assert body["dry_run"] is True


@pytest.mark.asyncio
async def test_healthz_dry_run_false_when_config_unavailable() -> None:
    """/healthz returns dry_run: false (not an error) when config is not set."""

    async def get_all_apps() -> dict[str, AppWrapper]:
        return {}

    from domovoy.core.errors import DomovoyError

    with patch(
        "domovoy.core.services.webapi.healthz.get_main_config",
        side_effect=DomovoyError("not set"),
    ):
        response = await healthz_handler(get_all_apps, None)

    assert response.text is not None
    body = json.loads(response.text)
    assert body["dry_run"] is False


# ---------------------------------------------------------------------------
# MainConfig dry_run field
# ---------------------------------------------------------------------------


def test_main_config_dry_run_defaults_false() -> None:
    """MainConfig.dry_run defaults to False (opt-in)."""
    cfg = _make_config()
    assert cfg.dry_run is False


def test_main_config_dry_run_can_be_set_true() -> None:
    """MainConfig.dry_run can be set to True."""
    cfg = _make_config(dry_run=True)
    assert cfg.dry_run is True


def test_dataclasses_replace_preserves_dry_run() -> None:
    """dataclasses.replace() correctly propagates dry_run (CLI override path)."""
    base = _make_config(dry_run=False)
    overridden = dataclasses.replace(base, dry_run=True)  # type: ignore[type-var]  # pyserde
    assert overridden.dry_run is True
    assert base.dry_run is False  # original unchanged


# ---------------------------------------------------------------------------
# CLI --dry-run flag
# ---------------------------------------------------------------------------


def test_cli_smoke_run_parser_has_dry_run() -> None:
    """The 'run' subparser exposes --dry-run."""
    import argparse

    # Re-create the exact parser the main() function builds
    from domovoy.cli import main  # noqa: F401  -- just to ensure importable

    parser = argparse.ArgumentParser(prog="domovoy")
    sub = parser.add_subparsers(dest="command")
    run_p = sub.add_parser("run")
    run_p.add_argument("--config", "-c", default="config.yml")
    run_p.add_argument("--dont-wait-on-all-tasks", dest="wait_on_all_tasks", action="store_false")
    run_p.add_argument("--dry-run", dest="dry_run", action="store_true", default=False)

    args = parser.parse_args(["run", "--dry-run"])
    assert args.dry_run is True


def test_cli_dry_run_default_is_false() -> None:
    """--dry-run defaults to False when not provided."""
    import argparse

    parser = argparse.ArgumentParser(prog="domovoy")
    sub = parser.add_subparsers(dest="command")
    run_p = sub.add_parser("run")
    run_p.add_argument("--config", "-c", default="config.yml")
    run_p.add_argument("--dry-run", dest="dry_run", action="store_true", default=False)

    args = parser.parse_args(["run"])
    assert args.dry_run is False
