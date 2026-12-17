"""Tests for MCP home-debugging tools.

Covers:
  - get_entity_state   — happy path, HA-disabled, entity-not-found
  - search_entities    — matching by id/name/area/label, HA-disabled, empty query
  - get_app_source     — happy path, unknown app, path containment, size cap, missing file
  - list_webhooks      — empty and populated
  - get_recent_errors_summary — grouping, window filtering, HA-not-needed
  - get_entity_history — happy path, HA-disabled, HA-disconnected, error passthrough
  - Tool-list: new tools appear in TOOLS and dispatch map
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import tempfile
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.core.app_infra import AppWrapper, WebhookCallbackRegistration
from domovoy.core.logging.ring_buffer_handler import LogEntry
from domovoy.core.services.webapi.mcp.server import TOOLS, _dispatch
from domovoy.core.services.webapi.mcp.tools import McpTools


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _no_logs(**_: Any) -> list[LogEntry]:
    return []


async def _no_apps() -> dict[str, Any]:
    return {}


def _make_tools(
    apps: dict[str, Any] | None = None,
    log_entries: list[LogEntry] | None = None,
    hass_core: Any | None = None,
    app_path: str | None = None,
) -> McpTools:
    async def _apps_fn() -> dict[str, Any]:
        return apps or {}

    def _logs_fn(**_: Any) -> list[LogEntry]:
        return log_entries or []

    return McpTools(
        get_all_apps_by_name=_apps_fn,
        get_log_entries=_logs_fn,
        hass_core=hass_core,
        app_path=app_path,
    )


def _mock_hass_core(
    entities: list[dict[str, Any]] | None = None,
    registry_entities: dict[Any, Any] | None = None,
    registry_areas: dict[Any, Any] | None = None,
    *,
    is_connected: bool = True,
) -> MagicMock:
    """Build a lightweight HassCore mock."""
    from domovoy.plugins.hass.core import EntityState
    from domovoy.plugins.hass.domains import get_type_instance_for_entity_id

    core = MagicMock()
    core.is_connected.return_value = is_connected

    # Build entity state objects
    entity_states: dict[Any, EntityState] = {}
    for e in entities or []:
        eid = get_type_instance_for_entity_id(e["entity_id"])
        state = MagicMock(spec=EntityState)
        state.entity_id = eid
        state.state = e.get("state", "on")
        state.attributes = e.get("attributes", {})
        state.last_changed = e.get("last_changed", dt.datetime(2026, 1, 1, tzinfo=dt.UTC))
        state.last_updated = e.get("last_updated", dt.datetime(2026, 1, 1, tzinfo=dt.UTC))
        entity_states[eid] = state

    def _get_state(eid: Any) -> EntityState | None:
        return entity_states.get(eid)

    core.get_state = _get_state
    core.get_all_entities.return_value = list(entity_states.values())
    core.get_registry_entities.return_value = registry_entities or {}
    core.get_registry_areas.return_value = registry_areas or {}

    return core


def _make_app_wrapper(
    app_name: str,
    filepath: str = "/apps/my_apps.py",
    webhook_paths: list[str] | None = None,
) -> AppWrapper:
    wrapper = MagicMock(spec=AppWrapper)
    wrapper.app_name = app_name
    wrapper.filepath = filepath
    wrapper.class_name = "MyApp"
    wrapper.module_name = "my_apps"
    wrapper.status = "running"
    wrapper.scheduler_callbacks = {}
    wrapper.event_callbacks = {}

    wh: dict[str, WebhookCallbackRegistration] = {}
    for i, path in enumerate(webhook_paths or []):
        reg = MagicMock(spec=WebhookCallbackRegistration)
        reg.webhook_path = path
        reg.allowed_methods = ["POST"]
        reg.auth_policy = None
        wh[f"wh-{i}"] = reg
    wrapper.webhook_callbacks = wh
    return wrapper


# ---------------------------------------------------------------------------
# Tool-list presence
# ---------------------------------------------------------------------------


def test_home_debug_tools_in_tool_list() -> None:
    names = {t.name for t in TOOLS}
    expected = {
        "get_entity_state",
        "search_entities",
        "get_app_source",
        "list_webhooks",
        "get_recent_errors_summary",
        "get_entity_history",
    }
    assert expected <= names


# ---------------------------------------------------------------------------
# get_entity_state
# ---------------------------------------------------------------------------


async def test_get_entity_state_hass_disabled() -> None:
    tools = _make_tools()
    result = await tools.get_entity_state("light.living_room")
    assert "error" in result
    assert "HA is not configured" in result["error"]


async def test_get_entity_state_entity_not_found() -> None:
    hass = _mock_hass_core(entities=[])
    tools = _make_tools(hass_core=hass)
    result = await tools.get_entity_state("light.missing")
    assert "error" in result
    assert "not found" in result["error"]


async def test_get_entity_state_happy_path() -> None:
    hass = _mock_hass_core(
        entities=[
            {
                "entity_id": "light.living_room",
                "state": "on",
                "attributes": {"brightness": 200, "friendly_name": "Living Room"},
                "last_changed": dt.datetime(2026, 6, 1, 10, tzinfo=dt.UTC),
                "last_updated": dt.datetime(2026, 6, 1, 10, 5, tzinfo=dt.UTC),
            }
        ]
    )
    tools = _make_tools(hass_core=hass)
    result = await tools.get_entity_state("light.living_room")
    assert "error" not in result
    assert result["entity_id"] == "light.living_room"
    assert result["state"] == "on"
    assert result["attributes"]["brightness"] == 200
    assert "last_changed" in result
    assert "last_updated" in result
    # Must be JSON-serializable
    json.dumps(result)


async def test_dispatch_get_entity_state_hass_disabled() -> None:
    tools = _make_tools()
    result = await _dispatch(tools, "get_entity_state", {"entity_id": "light.x"})
    payload = json.loads(result[0].text)
    assert "error" in payload


# ---------------------------------------------------------------------------
# search_entities
# ---------------------------------------------------------------------------


async def test_search_entities_hass_disabled_returns_empty() -> None:
    tools = _make_tools()
    result = await tools.search_entities("light")
    assert result == []


async def test_search_entities_match_by_entity_id() -> None:
    hass = _mock_hass_core(
        entities=[
            {"entity_id": "light.hallway", "state": "off", "attributes": {}},
            {"entity_id": "switch.heater", "state": "on", "attributes": {}},
        ]
    )
    tools = _make_tools(hass_core=hass)
    result = await tools.search_entities("hallway")
    assert len(result) == 1
    assert result[0]["entity_id"] == "light.hallway"


async def test_search_entities_match_by_friendly_name() -> None:
    hass = _mock_hass_core(
        entities=[
            {
                "entity_id": "light.x",
                "state": "on",
                "attributes": {"friendly_name": "Kitchen Counter"},
            }
        ]
    )
    tools = _make_tools(hass_core=hass)
    result = await tools.search_entities("kitchen")
    assert len(result) == 1
    assert result[0]["friendly_name"] == "Kitchen Counter"


async def test_search_entities_match_by_area() -> None:
    from domovoy.plugins.hass.registry import Area, EntityRegistryEntry
    from domovoy.plugins.hass.domains import get_type_instance_for_entity_id

    eid = get_type_instance_for_entity_id("sensor.temp")
    area = Area(id="basement", name="Basement")
    reg_entry = MagicMock(spec=EntityRegistryEntry)
    reg_entry.area_id = "basement"
    reg_entry.labels = []
    registry_areas = {"basement": area}
    registry_entities = {eid: reg_entry}

    hass = _mock_hass_core(
        entities=[{"entity_id": "sensor.temp", "state": "21.0", "attributes": {}}],
        registry_entities=registry_entities,
        registry_areas=registry_areas,
    )
    tools = _make_tools(hass_core=hass)
    result = await tools.search_entities("basement")
    assert len(result) == 1
    assert result[0]["entity_id"] == "sensor.temp"
    assert result[0]["area"] == "Basement"


async def test_search_entities_match_by_label() -> None:
    from domovoy.plugins.hass.registry import EntityRegistryEntry
    from domovoy.plugins.hass.domains import get_type_instance_for_entity_id

    eid = get_type_instance_for_entity_id("binary_sensor.door")
    reg_entry = MagicMock(spec=EntityRegistryEntry)
    reg_entry.area_id = None
    reg_entry.labels = ["security", "critical"]
    registry_entities = {eid: reg_entry}

    hass = _mock_hass_core(
        entities=[{"entity_id": "binary_sensor.door", "state": "off", "attributes": {}}],
        registry_entities=registry_entities,
    )
    tools = _make_tools(hass_core=hass)
    result = await tools.search_entities("security")
    assert len(result) == 1
    assert "security" in result[0]["labels"]


async def test_search_entities_empty_query_returns_empty() -> None:
    hass = _mock_hass_core(entities=[{"entity_id": "light.x", "state": "on", "attributes": {}}])
    tools = _make_tools(hass_core=hass)
    result = await tools.search_entities("   ")
    assert result == []


async def test_search_entities_result_is_json_serializable() -> None:
    hass = _mock_hass_core(
        entities=[{"entity_id": "light.room", "state": "on", "attributes": {"friendly_name": "Room"}}]
    )
    tools = _make_tools(hass_core=hass)
    result = await tools.search_entities("room")
    json.dumps(result)


# ---------------------------------------------------------------------------
# get_app_source
# ---------------------------------------------------------------------------


async def test_get_app_source_unknown_app() -> None:
    tools = _make_tools()
    result = await tools.get_app_source("no_such_app")
    assert "error" in result
    assert "not found" in result["error"]


async def test_get_app_source_happy_path() -> None:
    with tempfile.NamedTemporaryFile(suffix="_apps.py", delete=False, mode="wb") as f:
        f.write(b"# hello app\nclass MyApp: pass\n")
        tmp_path = f.name
    try:
        wrapper = _make_app_wrapper("myapp", filepath=tmp_path)
        tools = _make_tools(apps={"myapp": wrapper}, app_path=str(pathlib.Path(tmp_path).parent))
        result = await tools.get_app_source("myapp")
        assert "error" not in result
        assert result["app_name"] == "myapp"
        assert "hello app" in result["content"]
        assert result["truncated"] is False
        assert result["size_bytes"] > 0
    finally:
        pathlib.Path(tmp_path).unlink()  # noqa: ASYNC240  (sync cleanup in finally; safe in tests)


async def test_get_app_source_path_containment_refuses_outside_app_path() -> None:
    with tempfile.NamedTemporaryFile(suffix=".py", delete=False, mode="wb") as f:
        f.write(b"secret_key = 'abc'\n")
        tmp_path = f.name
    try:
        wrapper = _make_app_wrapper("secrets_app", filepath=tmp_path)
        # app_path points somewhere else
        tools = _make_tools(apps={"secrets_app": wrapper}, app_path="/some/other/dir")
        result = await tools.get_app_source("secrets_app")
        assert "error" in result
        assert "outside" in result["error"]
    finally:
        pathlib.Path(tmp_path).unlink()  # noqa: ASYNC240  (sync cleanup in finally; safe in tests)


async def test_get_app_source_missing_file() -> None:
    wrapper = _make_app_wrapper("myapp", filepath="/nonexistent/path/my_apps.py")
    tools = _make_tools(apps={"myapp": wrapper})
    result = await tools.get_app_source("myapp")
    assert "error" in result
    assert "not found" in result["error"]


async def test_get_app_source_truncates_large_file() -> None:
    from domovoy.core.services.webapi.mcp.tools import _APP_SOURCE_SIZE_CAP

    with tempfile.NamedTemporaryFile(suffix="_apps.py", delete=False, mode="wb") as f:
        big_content = b"x" * (_APP_SOURCE_SIZE_CAP + 1000)
        f.write(big_content)
        tmp_path = f.name
    try:
        wrapper = _make_app_wrapper("bigapp", filepath=tmp_path)
        tools = _make_tools(apps={"bigapp": wrapper}, app_path=str(pathlib.Path(tmp_path).parent))
        result = await tools.get_app_source("bigapp")
        assert result["truncated"] is True
        assert result["size_bytes"] == _APP_SOURCE_SIZE_CAP + 1000
        assert len(result["content"]) == _APP_SOURCE_SIZE_CAP
    finally:
        pathlib.Path(tmp_path).unlink()  # noqa: ASYNC240  (sync cleanup in finally; safe in tests)


async def test_dispatch_get_app_source_unknown_app() -> None:
    tools = _make_tools()
    result = await _dispatch(tools, "get_app_source", {"app_name": "ghost"})
    payload = json.loads(result[0].text)
    assert "error" in payload


# ---------------------------------------------------------------------------
# list_webhooks
# ---------------------------------------------------------------------------


async def test_list_webhooks_empty() -> None:
    tools = _make_tools()
    result = await tools.list_webhooks()
    assert result == []


async def test_list_webhooks_returns_routes() -> None:
    wrapper = _make_app_wrapper("myapp", webhook_paths=["/notify", "/status"])
    tools = _make_tools(apps={"myapp": wrapper})
    result = await tools.list_webhooks()
    assert len(result) == 2
    paths = {r["path"] for r in result}
    assert paths == {"/notify", "/status"}
    for r in result:
        assert r["app_name"] == "myapp"
        assert r["has_auth"] is False
    json.dumps(result)


async def test_list_webhooks_has_auth_true_when_policy_set() -> None:
    wrapper = _make_app_wrapper("myapp", webhook_paths=["/secure"])
    # Override auth_policy on the registration
    for reg in wrapper.webhook_callbacks.values():
        reg.auth_policy = MagicMock()
    tools = _make_tools(apps={"myapp": wrapper})
    result = await tools.list_webhooks()
    assert result[0]["has_auth"] is True


async def test_dispatch_list_webhooks() -> None:
    tools = _make_tools()
    result = await _dispatch(tools, "list_webhooks", {})
    payload = json.loads(result[0].text)
    assert payload == []


# ---------------------------------------------------------------------------
# get_recent_errors_summary
# ---------------------------------------------------------------------------


def _make_log_entry(
    app_name: str | None,
    message: str,
    level: str = "ERROR",
    level_no: int = 40,
    offset_seconds: int = 0,
) -> LogEntry:
    # Use a timestamp 1 hour ago (always within any reasonable window).
    base = dt.datetime.now(tz=dt.UTC) - dt.timedelta(hours=1) + dt.timedelta(seconds=offset_seconds)
    return LogEntry(
        timestamp=base,
        level=level,
        level_no=level_no,
        logger_name="test",
        app_name=app_name,
        message=message,
    )


async def test_get_recent_errors_summary_empty_when_no_errors() -> None:
    tools = _make_tools()
    result = await tools.get_recent_errors_summary(hours=24.0)
    assert result["app_count"] == 0
    assert result["errors"] == []
    json.dumps(result)


async def test_get_recent_errors_summary_groups_by_app() -> None:
    entries = [
        _make_log_entry("app_a", "boom", offset_seconds=0),
        _make_log_entry("app_a", "crash", offset_seconds=1),
        _make_log_entry("app_b", "error", offset_seconds=2),
    ]
    tools = _make_tools(log_entries=entries)
    result = await tools.get_recent_errors_summary(hours=24.0)
    assert result["app_count"] == 2
    by_name = {r["app_name"]: r for r in result["errors"]}
    assert by_name["app_a"]["error_count"] == 2
    assert by_name["app_b"]["error_count"] == 1
    # Sorted descending by error_count
    assert result["errors"][0]["app_name"] == "app_a"
    json.dumps(result)


async def test_get_recent_errors_summary_window_filtering() -> None:
    """Entries before the window should be excluded."""
    very_old = LogEntry(
        timestamp=dt.datetime(2020, 1, 1, tzinfo=dt.UTC),
        level="ERROR",
        level_no=40,
        logger_name="test",
        app_name="old_app",
        message="ancient error",
    )
    recent = _make_log_entry("new_app", "recent error")

    tools = _make_tools(log_entries=[very_old, recent])
    # Use 2h window so the "recent" entry (1h ago) falls inside but "very_old" doesn't.
    result = await tools.get_recent_errors_summary(hours=2.0)
    names = {r["app_name"] for r in result["errors"]}
    assert "old_app" not in names
    assert "new_app" in names


async def test_get_recent_errors_summary_engine_key_for_no_app_name() -> None:
    entries = [_make_log_entry(None, "engine error")]
    tools = _make_tools(log_entries=entries)
    result = await tools.get_recent_errors_summary(hours=24.0)
    names = {r["app_name"] for r in result["errors"]}
    assert "__engine__" in names


async def test_dispatch_get_recent_errors_summary() -> None:
    tools = _make_tools()
    result = await _dispatch(tools, "get_recent_errors_summary", {})
    payload = json.loads(result[0].text)
    assert "errors" in payload
    assert "app_count" in payload


# ---------------------------------------------------------------------------
# get_entity_history
# ---------------------------------------------------------------------------


async def test_get_entity_history_hass_disabled() -> None:
    tools = _make_tools()
    result = await tools.get_entity_history("sensor.temp", hours=1.0)
    assert "error" in result
    assert "HA is not configured" in result["error"]


async def test_get_entity_history_hass_disconnected() -> None:
    hass = _mock_hass_core(is_connected=False)
    tools = _make_tools(hass_core=hass)
    result = await tools.get_entity_history("sensor.temp", hours=1.0)
    assert "error" in result
    assert "not currently connected" in result["error"]


async def test_get_entity_history_happy_path() -> None:
    hass = _mock_hass_core(is_connected=True)
    history_data = {
        "sensor.temp": [
            {"s": "21.5", "lc": "2026-06-01T10:00:00+00:00", "lu": "2026-06-01T10:00:00+00:00"},
            {"s": "22.0", "lc": "2026-06-01T10:30:00+00:00", "lu": "2026-06-01T10:30:00+00:00"},
        ]
    }
    hass.get_history = AsyncMock(return_value=history_data)
    tools = _make_tools(hass_core=hass)
    result = await tools.get_entity_history("sensor.temp", hours=1.0)
    assert "error" not in result
    assert result["entity_id"] == "sensor.temp"
    assert result["count"] == 2
    assert result["history"][0]["state"] == "21.5"
    assert result["history"][1]["state"] == "22.0"
    json.dumps(result)


async def test_get_entity_history_error_on_get_history_failure() -> None:
    hass = _mock_hass_core(is_connected=True)
    hass.get_history = AsyncMock(side_effect=RuntimeError("HA died"))
    tools = _make_tools(hass_core=hass)
    result = await tools.get_entity_history("sensor.temp", hours=1.0)
    assert "error" in result
    assert "history fetch failed" in result["error"]


async def test_get_entity_history_clamps_hours() -> None:
    """Hours > 72 is clamped to 72."""
    hass = _mock_hass_core(is_connected=True)
    hass.get_history = AsyncMock(return_value={})
    tools = _make_tools(hass_core=hass)
    result = await tools.get_entity_history("sensor.x", hours=999.0)
    # Should not error; hours should have been clamped
    assert "error" not in result
    assert result["hours"] == 72.0


async def test_dispatch_get_entity_history_hass_disabled() -> None:
    tools = _make_tools()
    result = await _dispatch(tools, "get_entity_history", {"entity_id": "sensor.x"})
    payload = json.loads(result[0].text)
    assert "error" in payload
