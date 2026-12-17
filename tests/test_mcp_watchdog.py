"""MCP ``get_watchdog_history`` tool."""

from __future__ import annotations

import datetime
import json
from typing import Any

from domovoy.core.services.webapi.mcp.server import TOOLS, _dispatch
from domovoy.core.services.webapi.mcp.tools import McpTools
from domovoy.core.watchdog import WatchdogOutcome, WatchdogRestartRecord


async def _no_apps() -> dict[str, Any]:
    return {}


def _no_logs(**_: Any) -> list[Any]:
    return []


def _sample_record() -> WatchdogRestartRecord:
    return WatchdogRestartRecord(
        app_name="flaky",
        timestamp=datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC),
        attempt=3,
        max_attempts=5,
        backoff_seconds=600.0,
        outcome=WatchdogOutcome.EXHAUSTED,
        error_summary="RuntimeError: cloud API timeout",
    )


def test_watchdog_tool_is_registered() -> None:
    names = {t.name for t in TOOLS}
    assert "get_watchdog_history" in names


async def test_get_watchdog_history_serializes() -> None:
    tools = McpTools(
        get_all_apps_by_name=_no_apps,
        get_log_entries=_no_logs,
        watchdog_history_source=lambda _limit: [_sample_record()],
    )
    result = await tools.get_watchdog_history(limit=5)
    assert result["count"] == 1
    record = result["restarts"][0]
    assert record["app_name"] == "flaky"
    assert record["attempt"] == 3
    assert record["outcome"] == "exhausted"
    assert record["backoff_seconds"] == 600.0
    json.dumps(result)  # history persistence serializability


async def test_get_watchdog_history_empty_without_source() -> None:
    tools = McpTools(get_all_apps_by_name=_no_apps, get_log_entries=_no_logs)
    result = await tools.get_watchdog_history()
    assert result == {"count": 0, "restarts": []}


async def test_dispatch_get_watchdog_history() -> None:
    tools = McpTools(
        get_all_apps_by_name=_no_apps,
        get_log_entries=_no_logs,
        watchdog_history_source=lambda _limit: [_sample_record()],
    )
    result = await _dispatch(tools, "get_watchdog_history", {"limit": 3})
    payload = json.loads(result[0].text)
    assert payload["count"] == 1
    assert payload["restarts"][0]["app_name"] == "flaky"
