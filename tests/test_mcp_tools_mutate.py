from __future__ import annotations

from typing import Any

from domovoy.core.app_infra import AppActionResult
from domovoy.core.logging.ring_buffer_handler import LogEntry
from domovoy.core.services.webapi.mcp.tools import McpTools


async def _empty_apps() -> dict[str, Any]:
    return {}


def _empty_logs(**_: Any) -> list[LogEntry]:
    return []


async def test_restart_app_requires_confirm() -> None:
    tools = McpTools(
        get_all_apps_by_name=_empty_apps,
        get_log_entries=_empty_logs,
        restart_app_callable=lambda name: AppActionResult(success=True, message=f"ok {name}"),  # pyright: ignore[reportArgumentType] -- sync stub; callback path never reached in this test
        request_shutdown=lambda: None,
    )

    result = await tools.restart_app("foo")
    assert result["success"] is False
    assert "confirm" in result["message"].lower()


async def test_restart_app_rejects_blank_name() -> None:
    tools = McpTools(
        get_all_apps_by_name=_empty_apps,
        get_log_entries=_empty_logs,
        restart_app_callable=lambda name: AppActionResult(success=True, message=f"ok {name}"),  # pyright: ignore[reportArgumentType] -- sync stub; callback path never reached in this test
        request_shutdown=lambda: None,
    )

    result = await tools.restart_app(" ", confirm=True)
    assert result["success"] is False
    assert "app_name" in result["message"]


async def test_restart_app_delegates_when_confirmed() -> None:
    seen: dict[str, str] = {}

    async def fake_restart(name: str) -> AppActionResult:
        seen["name"] = name
        return AppActionResult(success=True, message="ok")

    tools = McpTools(
        get_all_apps_by_name=_empty_apps,
        get_log_entries=_empty_logs,
        restart_app_callable=fake_restart,
        request_shutdown=lambda: None,
    )

    result = await tools.restart_app("foo", confirm=True)
    assert result == {"success": True, "message": "ok"}
    assert seen["name"] == "foo"


async def test_restart_app_reports_failed_engine_result() -> None:
    async def fake_restart(name: str) -> AppActionResult:
        return AppActionResult(success=False, message=f"failed {name}")

    tools = McpTools(
        get_all_apps_by_name=_empty_apps,
        get_log_entries=_empty_logs,
        restart_app_callable=fake_restart,
        request_shutdown=lambda: None,
    )

    result = await tools.restart_app("foo", confirm=True)
    assert result == {"success": False, "message": "failed foo"}


async def test_restart_app_unconfigured_returns_error() -> None:
    tools = McpTools(
        get_all_apps_by_name=_empty_apps,
        get_log_entries=_empty_logs,
    )
    result = await tools.restart_app("foo", confirm=True)
    assert result["success"] is False
    assert "not configured" in result["message"].lower()


async def test_shutdown_requires_confirm() -> None:
    tools = McpTools(
        get_all_apps_by_name=_empty_apps,
        get_log_entries=_empty_logs,
        request_shutdown=lambda: None,
    )
    result = await tools.shutdown_engine(confirm=False)
    assert result["success"] is False
    assert "confirm" in result["message"].lower()


async def test_shutdown_calls_request_shutdown_when_confirmed() -> None:
    called = {"n": 0}

    def shutdown() -> None:
        called["n"] += 1

    tools = McpTools(
        get_all_apps_by_name=_empty_apps,
        get_log_entries=_empty_logs,
        request_shutdown=shutdown,
    )
    result = await tools.shutdown_engine(confirm=True)
    assert result["success"] is True
    assert called["n"] == 1


async def test_shutdown_unconfigured_returns_error() -> None:
    tools = McpTools(
        get_all_apps_by_name=_empty_apps,
        get_log_entries=_empty_logs,
    )
    result = await tools.shutdown_engine(confirm=True)
    assert result["success"] is False
    assert "not configured" in result["message"].lower()
