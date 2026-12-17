"""MCP ``get_recent_reloads`` + ``reload`` tools."""

from __future__ import annotations

import datetime
import json
from typing import Any

from domovoy.core.reload_history import (
    AppReloadOutcome,
    AppReloadStatus,
    ReloadEvent,
    ReloadOutcome,
    ReloadTrigger,
)
from domovoy.core.services.webapi.mcp.server import TOOLS, _dispatch
from domovoy.core.services.webapi.mcp.tools import McpTools


async def _no_apps() -> dict[str, Any]:
    return {}


def _no_logs(**_: Any) -> list[Any]:
    return []


def _sample_event() -> ReloadEvent:
    return ReloadEvent(
        reload_id=3,
        timestamp=datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC),
        trigger=ReloadTrigger.ON_DEMAND,
        trigger_files=["/apps/a_apps.py"],
        modules_reloaded=["apps.a_apps"],
        apps_terminated=["a"],
        apps_started=[],
        app_outcomes=[
            AppReloadOutcome(
                app_name="a",
                status=AppReloadStatus.FAILED,
                status_before="running",
                first_error_line="RuntimeError: nope",
            ),
        ],
        outcome=ReloadOutcome.PARTIAL,
        old_code_still_running=False,
    )


def test_reload_tools_are_registered() -> None:
    names = {t.name for t in TOOLS}
    assert "get_recent_reloads" in names
    assert "reload" in names


async def test_get_recent_reloads_serializes_history() -> None:
    tools = McpTools(
        get_all_apps_by_name=_no_apps,
        get_log_entries=_no_logs,
        get_reload_history=lambda _limit: [_sample_event()],
    )
    result = await tools.get_recent_reloads(limit=5)
    assert result["count"] == 1
    reload = result["reloads"][0]
    assert reload["reload_id"] == 3
    assert reload["outcome"] == "partial"
    assert reload["app_outcomes"][0]["regressed"] is True
    # Must be JSON-serializable.
    json.dumps(result)


async def test_get_recent_reloads_empty_without_history() -> None:
    tools = McpTools(get_all_apps_by_name=_no_apps, get_log_entries=_no_logs)
    result = await tools.get_recent_reloads()
    assert result == {"count": 0, "reloads": []}


async def test_reload_tool_routes_and_returns_event() -> None:
    calls: list[str] = []

    class _Result:
        success = True
        message = "ok"
        event = _sample_event()

    async def _reload(target: str) -> _Result:
        calls.append(target)
        return _Result()

    tools = McpTools(
        get_all_apps_by_name=_no_apps,
        get_log_entries=_no_logs,
        reload_on_demand=_reload,
    )
    result = await tools.reload("a")
    assert calls == ["a"]
    assert result["success"] is True
    assert result["event"]["reload_id"] == 3


async def test_reload_tool_rejects_empty_target() -> None:
    tools = McpTools(get_all_apps_by_name=_no_apps, get_log_entries=_no_logs, reload_on_demand=None)
    result = await tools.reload("   ")
    assert result["success"] is False


async def test_reload_tool_not_configured() -> None:
    tools = McpTools(get_all_apps_by_name=_no_apps, get_log_entries=_no_logs)
    result = await tools.reload("a")
    assert result["success"] is False
    assert "not configured" in result["message"]


async def test_dispatch_get_recent_reloads() -> None:
    tools = McpTools(
        get_all_apps_by_name=_no_apps,
        get_log_entries=_no_logs,
        get_reload_history=lambda _limit: [_sample_event()],
    )
    result = await _dispatch(tools, "get_recent_reloads", {"limit": 3})
    payload = json.loads(result[0].text)
    assert payload["count"] == 1
