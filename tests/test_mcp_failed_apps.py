"""MCP find_failing_apps / get_engine_stats must surface apps that
failed at initialize() and therefore have no live instance (so they are absent
from get_all_apps_by_name). Wired via the get_failed_app_infos hook.
"""

from __future__ import annotations

import datetime
from typing import Any

from domovoy.core.services.webapi.mcp.tools import McpTools


async def _no_apps() -> dict[str, Any]:
    return {}


def _no_logs(**_: Any) -> list[Any]:
    return []


def _one_error_log(**_: Any) -> list[Any]:
    class _Entry:
        timestamp = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        level = "ERROR"
        logger_name = "boom_app"
        message = "boom failed to initialize"
        app_name = "boom"

    return [_Entry()]


async def _failed_infos() -> list[dict[str, Any]]:
    return [
        {
            "app_name": "boom",
            "class_name": "BoomApp",
            "filepath": "/apps/boom_apps.py",
            "module_name": "apps.boom_apps",
            "status": "failed",
        },
    ]


async def test_find_failing_apps_includes_failed_at_init() -> None:
    tools = McpTools(
        get_all_apps_by_name=_no_apps,
        get_log_entries=_one_error_log,
        get_failed_app_infos=_failed_infos,
    )
    result = await tools.find_failing_apps()
    assert len(result) == 1
    entry = result[0]
    assert entry["app_name"] == "boom"
    assert entry["status"] == "failed"
    assert entry["class_name"] == "BoomApp"
    assert len(entry["recent_errors"]) == 1


async def test_find_failing_apps_no_hook_is_empty() -> None:
    tools = McpTools(get_all_apps_by_name=_no_apps, get_log_entries=_no_logs)
    assert await tools.find_failing_apps() == []


async def test_find_failing_apps_dedupes_live_and_failed_infos() -> None:
    """If an app is somehow present both as a live failed wrapper and in the
    failed-infos list, it appears only once."""

    class _Wrapper:
        app_name = "boom"
        class_name = "BoomApp"
        filepath = "/apps/boom_apps.py"
        module_name = "apps.boom_apps"
        status = "failed"

    async def _live_apps() -> dict[str, Any]:
        return {"boom": _Wrapper()}

    tools = McpTools(
        get_all_apps_by_name=_live_apps,
        get_log_entries=_no_logs,
        get_failed_app_infos=_failed_infos,
    )
    result = await tools.find_failing_apps()
    assert [e["app_name"] for e in result] == ["boom"]


async def test_get_engine_stats_counts_failed_at_init() -> None:
    tools = McpTools(
        get_all_apps_by_name=_no_apps,
        get_log_entries=_no_logs,
        get_failed_app_infos=_failed_infos,
    )
    stats = await tools.get_engine_stats()
    assert stats["app_counts_by_status"].get("failed") == 1
