from __future__ import annotations

import datetime as dt
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from domovoy.core.logging.ring_buffer_handler import LogEntry
from domovoy.core.services.webapi.mcp.tools import McpTools


def _make_log(
    *,
    level: str = "ERROR",
    level_no: int = logging.ERROR,
    app_name: str | None = "beta",
    message: str = "boom",
    logger_name: str = "domovoy.app.beta",
    timestamp: dt.datetime | None = None,
) -> LogEntry:
    return LogEntry(
        timestamp=timestamp or dt.datetime(2026, 5, 7, 12, 0, 0, tzinfo=dt.UTC),
        level=level,
        level_no=level_no,
        logger_name=logger_name,
        app_name=app_name,
        message=message,
    )


def _fake_app(
    name: str,
    status: str = "running",
    *,
    scheduler_callbacks: dict[str, Any] | None = None,
    event_callbacks: dict[str, Any] | None = None,
    webhook_callbacks: dict[str, Any] | None = None,
    mqtt_callbacks: dict[str, Any] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        app_name=name,
        class_name=f"App_{name}",
        filepath=f"/apps/{name}.py",
        module_name=f"{name}_apps",
        status=status,
        scheduler_callbacks=scheduler_callbacks or {},
        event_callbacks=event_callbacks or {},
        webhook_callbacks=webhook_callbacks or {},
        mqtt_callbacks=mqtt_callbacks or {},
    )


def _fake_callback(
    callback_id: str,
    *,
    is_registered: bool = True,
    times_called: int = 0,
    last_call_datetime: dt.datetime | None = None,
    last_error_datetime: dt.datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=callback_id,
        is_registered=is_registered,
        times_called=times_called,
        last_call_datetime=last_call_datetime,
        last_error_datetime=last_error_datetime,
    )


@pytest.fixture
def boom_log() -> LogEntry:
    return _make_log()


@pytest.fixture
def info_log() -> LogEntry:
    return _make_log(
        level="INFO",
        level_no=logging.INFO,
        app_name="alpha",
        message="alpha started",
        logger_name="domovoy.app.alpha",
        timestamp=dt.datetime(2026, 5, 7, 11, 0, 0, tzinfo=dt.UTC),
    )


@pytest.fixture
def tools(boom_log: LogEntry, info_log: LogEntry) -> McpTools:
    apps = {
        "alpha": _fake_app(
            "alpha",
            scheduler_callbacks={"s1": _fake_callback("s1", times_called=3)},
            event_callbacks={"e1": _fake_callback("e1")},
        ),
        "beta": _fake_app("beta", "failed"),
    }

    all_logs = [info_log, boom_log]

    async def get_apps() -> dict[str, Any]:
        return apps

    def get_logs(
        *,
        app_name: str | None = None,
        min_level: int | None = None,
        limit: int = 100,
    ) -> list[LogEntry]:
        out = all_logs
        if app_name is not None:
            out = [e for e in out if e.app_name == app_name]
        if min_level is not None:
            out = [e for e in out if e.level_no >= min_level]
        return out[:limit]

    return McpTools(get_all_apps_by_name=get_apps, get_log_entries=get_logs)


async def test_list_apps_returns_all(tools: McpTools) -> None:
    result = await tools.list_apps()
    assert {a["app_name"] for a in result} == {"alpha", "beta"}
    # Shape contract: every entry has the full set of expected keys.
    expected_keys = {"app_name", "class_name", "filepath", "module_name", "status"}
    for entry in result:
        assert expected_keys <= entry.keys()


async def test_list_apps_status_filter(tools: McpTools) -> None:
    result = await tools.list_apps(status="failed")
    assert [a["app_name"] for a in result] == ["beta"]


async def test_list_apps_status_filter_no_match(tools: McpTools) -> None:
    result = await tools.list_apps(status="terminated")
    assert result == []


async def test_get_app_returns_callback_counts(tools: McpTools) -> None:
    result = await tools.get_app("alpha")
    assert result is not None
    assert result["app_name"] == "alpha"
    assert result["callback_counts"] == {"scheduler": 1, "event": 1, "webhook": 0, "mqtt": 0}


async def test_get_app_unknown_returns_none(tools: McpTools) -> None:
    assert await tools.get_app("nope") is None


async def test_list_callbacks_returns_all_kinds(tools: McpTools) -> None:
    result = await tools.list_callbacks("alpha")
    assert result is not None
    kinds = sorted(c["kind"] for c in result)
    assert kinds == ["event", "scheduler"]
    scheduler_entry = next(c for c in result if c["kind"] == "scheduler")
    assert scheduler_entry["id"] == "s1"
    assert scheduler_entry["times_called"] == 3
    assert scheduler_entry["last_call_datetime"] is None


async def test_list_callbacks_serializes_datetimes() -> None:
    cb_time = dt.datetime(2026, 5, 7, 9, 30, tzinfo=dt.UTC)
    apps = {
        "alpha": _fake_app(
            "alpha",
            scheduler_callbacks={
                "s1": _fake_callback("s1", last_call_datetime=cb_time, last_error_datetime=cb_time),
            },
        ),
    }

    async def get_apps() -> dict[str, Any]:
        return apps

    def get_logs(**_: Any) -> list[LogEntry]:
        return []

    tools = McpTools(get_all_apps_by_name=get_apps, get_log_entries=get_logs)
    result = await tools.list_callbacks("alpha")
    assert result is not None
    assert result[0]["last_call_datetime"] == cb_time.isoformat()
    assert result[0]["last_error_datetime"] == cb_time.isoformat()


async def test_list_callbacks_empty_for_app_with_no_callbacks() -> None:
    apps = {"alpha": _fake_app("alpha")}

    async def get_apps() -> dict[str, Any]:
        return apps

    def get_logs(**_: Any) -> list[LogEntry]:
        return []

    tools = McpTools(get_all_apps_by_name=get_apps, get_log_entries=get_logs)
    result = await tools.list_callbacks("alpha")
    assert result == []


async def test_list_callbacks_unknown_app_returns_none(tools: McpTools) -> None:
    assert await tools.list_callbacks("nope") is None


async def test_get_logs_no_filter(tools: McpTools) -> None:
    result = await tools.get_logs()
    assert len(result) == 2
    # Shape contract.
    expected_keys = {"timestamp", "level", "logger_name", "app_name", "message"}
    for entry in result:
        assert expected_keys <= entry.keys()


async def test_get_logs_app_filter(tools: McpTools) -> None:
    result = await tools.get_logs(app_name="beta")
    assert [e["message"] for e in result] == ["boom"]


async def test_get_logs_level_filter_translates_string(tools: McpTools) -> None:
    result = await tools.get_logs(level="ERROR")
    assert [e["app_name"] for e in result] == ["beta"]


async def test_get_logs_level_filter_trace_maps_to_5() -> None:
    captured: dict[str, Any] = {}

    async def get_apps() -> dict[str, Any]:
        return {}

    def get_logs(**kwargs: Any) -> list[LogEntry]:
        captured.update(kwargs)
        return []

    tools = McpTools(get_all_apps_by_name=get_apps, get_log_entries=get_logs)
    await tools.get_logs(level="TRACE")
    assert captured["min_level"] == 5


async def test_get_logs_level_filter_lowercase_works() -> None:
    captured: dict[str, Any] = {}

    async def get_apps() -> dict[str, Any]:
        return {}

    def get_logs(**kwargs: Any) -> list[LogEntry]:
        captured.update(kwargs)
        return []

    tools = McpTools(get_all_apps_by_name=get_apps, get_log_entries=get_logs)
    await tools.get_logs(level="warning")
    assert captured["min_level"] == logging.WARNING


async def test_get_logs_unknown_level_raises_value_error() -> None:
    async def get_apps() -> dict[str, Any]:
        return {}

    def get_logs(**_: Any) -> list[LogEntry]:
        return []

    tools = McpTools(get_all_apps_by_name=get_apps, get_log_entries=get_logs)
    with pytest.raises(ValueError, match="Unknown log level"):
        await tools.get_logs(level="loud")


async def test_get_logs_contains_filter(tools: McpTools) -> None:
    result = await tools.get_logs(contains="BOOM")
    assert len(result) == 1
    assert result[0]["message"] == "boom"


async def test_get_logs_contains_filter_no_match(tools: McpTools) -> None:
    result = await tools.get_logs(contains="nothing-matches")
    assert result == []


async def test_get_logs_since_filter(tools: McpTools) -> None:
    cutoff = dt.datetime(2026, 5, 7, 11, 30, 0, tzinfo=dt.UTC)
    result = await tools.get_logs(since=cutoff)
    # Only the boom log (12:00) is after the 11:30 cutoff.
    assert [e["message"] for e in result] == ["boom"]


async def test_get_logs_limit_passes_through() -> None:
    captured: dict[str, Any] = {}

    async def get_apps() -> dict[str, Any]:
        return {}

    def get_logs(**kwargs: Any) -> list[LogEntry]:
        captured.update(kwargs)
        return []

    tools = McpTools(get_all_apps_by_name=get_apps, get_log_entries=get_logs)
    await tools.get_logs(limit=5)
    assert captured["limit"] == 5


async def test_find_failing_apps_attaches_recent_errors(tools: McpTools, boom_log: LogEntry) -> None:
    result = await tools.find_failing_apps()
    assert len(result) == 1
    assert result[0]["app_name"] == "beta"
    assert result[0]["status"] == "failed"
    assert len(result[0]["recent_errors"]) == 1
    assert result[0]["recent_errors"][0]["message"] == boom_log.message


async def test_find_failing_apps_handles_failed_app_with_no_errors() -> None:
    apps = {"beta": _fake_app("beta", "failed")}

    async def get_apps() -> dict[str, Any]:
        return apps

    def get_logs(**_: Any) -> list[LogEntry]:
        return []

    tools = McpTools(get_all_apps_by_name=get_apps, get_log_entries=get_logs)
    result = await tools.find_failing_apps()
    assert len(result) == 1
    assert result[0]["recent_errors"] == []


async def test_find_failing_apps_empty_when_none_failed() -> None:
    apps = {"alpha": _fake_app("alpha")}

    async def get_apps() -> dict[str, Any]:
        return apps

    def get_logs(**_: Any) -> list[LogEntry]:
        return []

    tools = McpTools(get_all_apps_by_name=get_apps, get_log_entries=get_logs)
    result = await tools.find_failing_apps()
    assert result == []


async def test_find_failing_apps_passes_error_lines_as_limit() -> None:
    apps = {"beta": _fake_app("beta", "failed")}
    captured: dict[str, Any] = {}

    async def get_apps() -> dict[str, Any]:
        return apps

    def get_logs(**kwargs: Any) -> list[LogEntry]:
        captured.update(kwargs)
        return []

    tools = McpTools(get_all_apps_by_name=get_apps, get_log_entries=get_logs)
    await tools.find_failing_apps(error_lines=20)
    assert captured["limit"] == 20
    assert captured["min_level"] == logging.ERROR
    assert captured["app_name"] == "beta"


async def test_get_engine_stats_counts_by_status(tools: McpTools) -> None:
    stats = await tools.get_engine_stats()
    assert stats["app_counts_by_status"] == {"running": 1, "failed": 1}
    # alpha has 1 scheduler + 1 event = 2 callbacks; beta has none.
    assert stats["callback_count_total"] == 2


async def test_get_engine_stats_no_apps() -> None:
    async def get_apps() -> dict[str, Any]:
        return {}

    def get_logs(**_: Any) -> list[LogEntry]:
        return []

    tools = McpTools(get_all_apps_by_name=get_apps, get_log_entries=get_logs)
    stats = await tools.get_engine_stats()
    assert stats == {"app_counts_by_status": {}, "callback_count_total": 0}
