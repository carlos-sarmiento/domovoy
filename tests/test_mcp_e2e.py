from __future__ import annotations

import datetime as dt
import json
from typing import Any
from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from mcp import types as mcp_types

from domovoy.core.app_infra import AppActionResult
from domovoy.core.logging.ring_buffer_handler import LogEntry
from domovoy.core.services.webapi.mcp.server import (
    MCP_PATH,
    TOOLS,
    _build_server,
    _dispatch,
    attach_mcp,
    get_active_disconnect_pollers,
)
from domovoy.core.services.webapi.mcp.tools import McpTools


def _make_tools(restart_called: dict[str, str] | None = None) -> McpTools:
    async def _apps() -> dict[str, Any]:
        return {}

    def _logs(**_: Any) -> list[LogEntry]:
        return []

    async def _restart(name: str) -> AppActionResult:
        if restart_called is not None:
            restart_called["name"] = name
        return AppActionResult(success=True, message=f"restarted {name}")

    return McpTools(
        get_all_apps_by_name=_apps,
        get_log_entries=_logs,
        restart_app_callable=_restart,
        request_shutdown=lambda: None,
    )


@pytest.fixture
async def client():
    """Client with activation gating disabled.

    Used for tests that exercise the rest of the dispatcher / transport without
    the activate prelude.
    """
    app = web.Application()
    attach_mcp(
        app,
        token="test-token",
        mcp_tools=_make_tools(),
        require_activation=False,
    )
    async with TestClient(TestServer(app)) as c:
        yield c


@pytest.fixture
async def gated_client():
    """Client with activation gating enabled (the production default)."""
    app = web.Application()
    attach_mcp(
        app,
        token="test-token",
        mcp_tools=_make_tools(),
        require_activation=True,
        instance_name="test-domovoy",
    )
    async with TestClient(TestServer(app)) as c:
        yield c


# --- Direct dispatch tests (do not exercise Streamable HTTP transport) ---


def test_tool_list_contains_expected_names() -> None:
    names = {t.name for t in TOOLS}
    expected = {
        "list_apps",
        "get_app",
        "list_callbacks",
        "get_logs",
        "find_failing_apps",
        "get_engine_stats",
        "get_recent_reloads",
        "reload",
        "restart_app",
        "shutdown_engine",
        # MCP actions
        "list_app_actions",
        "invoke_app_action",
    }
    assert expected <= names


def test_tail_logs_omitted_from_tool_list() -> None:
    # tail_logs is intentionally not exposed via the request/response tool list;
    # streaming tools require notification-based plumbing not yet wired up.
    assert "tail_logs" not in {t.name for t in TOOLS}


async def test_dispatch_list_apps() -> None:
    tools = _make_tools()
    result = await _dispatch(tools, "list_apps", {})
    assert len(result) == 1
    payload = json.loads(result[0].text)
    assert payload == []


async def test_dispatch_unknown_tool_returns_error() -> None:
    tools = _make_tools()
    result = await _dispatch(tools, "no_such_tool", {})
    payload = json.loads(result[0].text)
    assert "error" in payload
    assert "no_such_tool" in payload["error"]


async def test_dispatch_restart_app() -> None:
    seen: dict[str, str] = {}
    tools = _make_tools(seen)
    result = await _dispatch(tools, "restart_app", {"app_name": "alpha", "confirm": True})
    payload = json.loads(result[0].text)
    assert payload == {"success": True, "message": "restarted alpha"}
    assert seen["name"] == "alpha"


async def test_dispatch_get_logs_invalid_level_returns_error() -> None:
    tools = _make_tools()
    result = await _dispatch(tools, "get_logs", {"level": "BOGUS"})
    payload = json.loads(result[0].text)
    assert "error" in payload


async def test_dispatch_get_logs_coerces_since_string() -> None:
    async def _apps() -> dict[str, Any]:
        return {}

    def _logs(**_: Any) -> list[LogEntry]:
        return [
            LogEntry(
                timestamp=dt.datetime(2026, 5, 7, 11, 0, tzinfo=dt.UTC),
                level="INFO",
                level_no=20,
                logger_name="x",
                app_name=None,
                message="old",
            ),
            LogEntry(
                timestamp=dt.datetime(2026, 5, 7, 12, 0, tzinfo=dt.UTC),
                level="INFO",
                level_no=20,
                logger_name="x",
                app_name=None,
                message="new",
            ),
        ]

    tools = McpTools(get_all_apps_by_name=_apps, get_log_entries=_logs)
    result = await _dispatch(tools, "get_logs", {"since": "2026-05-07T11:30:00Z"})
    payload = json.loads(result[0].text)
    assert [entry["message"] for entry in payload] == ["new"]


async def test_dispatch_get_logs_invalid_since_returns_validation_error() -> None:
    tools = _make_tools()
    result = await _dispatch(tools, "get_logs", {"since": "not-a-date"})
    payload = json.loads(result[0].text)
    assert payload["error"] == "since must be an RFC 3339 date-time string"


def test_build_server_smoke() -> None:
    server = _build_server(_make_tools())
    # Server should have the tool handlers registered.
    assert mcp_types.ListToolsRequest in server.request_handlers
    assert mcp_types.CallToolRequest in server.request_handlers


# --- HTTP transport tests (auth + minimal smoke through Streamable HTTP) ---


async def test_unauthorized_without_token(client: TestClient) -> None:
    resp = await client.post(
        MCP_PATH,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert resp.status == 401


async def test_unauthorized_wrong_token(client: TestClient) -> None:
    resp = await client.post(
        MCP_PATH,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={
            "Authorization": "Bearer wrong",
            "Accept": "application/json, text/event-stream",
        },
    )
    assert resp.status == 401


async def test_get_mcp_unauthorized(client: TestClient) -> None:
    resp = await client.get(MCP_PATH)
    assert resp.status == 401


async def test_delete_mcp_unauthorized(client: TestClient) -> None:
    resp = await client.delete(MCP_PATH)
    assert resp.status == 401


async def _read_body_payload(resp: Any) -> dict[str, Any]:
    body = await resp.text()
    if "data:" in body:
        for line in body.splitlines():
            if line.startswith("data:"):
                return json.loads(line.removeprefix("data:").strip())
        msg = "no data: line in SSE body"
        raise AssertionError(msg)
    return json.loads(body)


async def test_initialize_and_tools_list(client: TestClient) -> None:
    headers = {
        "Authorization": "Bearer test-token",
        "Accept": "application/json, text/event-stream",
    }

    init_resp = await client.post(
        MCP_PATH,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "e2e-test", "version": "1"},
            },
        },
    )
    assert init_resp.status == 200
    session_id = init_resp.headers.get("Mcp-Session-Id") or init_resp.headers.get("mcp-session-id")
    assert session_id is not None

    # The SDK requires a notifications/initialized after initialize for stateful sessions.
    notify_headers = {**headers, "Mcp-Session-Id": session_id}
    notify_resp = await client.post(
        MCP_PATH,
        headers=notify_headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    # Notifications return 202 Accepted (no body).
    assert notify_resp.status in (200, 202)

    list_resp = await client.post(
        MCP_PATH,
        headers=notify_headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    )
    assert list_resp.status == 200
    payload = await _read_body_payload(list_resp)
    names = {t["name"] for t in payload["result"]["tools"]}
    assert {
        "list_apps",
        "get_app",
        "list_callbacks",
        "get_logs",
        "find_failing_apps",
        "get_engine_stats",
        "get_recent_reloads",
        "reload",
        "restart_app",
        "shutdown_engine",
        "list_app_actions",
        "invoke_app_action",
    } <= names
    # fire_event is config-gated and off in the default test tools.
    assert "fire_event" not in names


async def test_tools_call_list_apps(client: TestClient) -> None:
    headers = {
        "Authorization": "Bearer test-token",
        "Accept": "application/json, text/event-stream",
    }
    init_resp = await client.post(
        MCP_PATH,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "e2e-test", "version": "1"},
            },
        },
    )
    session_id = init_resp.headers.get("Mcp-Session-Id") or init_resp.headers.get("mcp-session-id")
    assert session_id is not None

    notify_headers = {**headers, "Mcp-Session-Id": session_id}
    await client.post(
        MCP_PATH,
        headers=notify_headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )

    call_resp = await client.post(
        MCP_PATH,
        headers=notify_headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "list_apps", "arguments": {}},
        },
    )
    assert call_resp.status == 200
    payload = await _read_body_payload(call_resp)
    content = payload["result"]["content"]
    assert content[0]["type"] == "text"
    inner = json.loads(content[0]["text"])
    assert inner == []


async def test_repeated_mcp_requests_do_not_leave_disconnect_pollers(client: TestClient) -> None:
    headers, _ = await _initialize_session(client)

    for request_id in range(10, 13):
        resp = await client.post(
            MCP_PATH,
            headers=headers,
            json={"jsonrpc": "2.0", "id": request_id, "method": "tools/list"},
        )
        assert resp.status == 200
        await _read_body_payload(resp)
        assert get_active_disconnect_pollers() == 0


# --- Progressive disclosure (require_activation) and instance_name ---


async def _initialize_session(c: TestClient) -> tuple[dict[str, str], dict[str, Any]]:
    """Run the initialize + notifications/initialized handshake.

    Returns (headers_with_session_id, initialize_payload).
    """
    headers = {
        "Authorization": "Bearer test-token",
        "Accept": "application/json, text/event-stream",
    }
    init_resp = await c.post(
        MCP_PATH,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "e2e-test", "version": "1"},
            },
        },
    )
    session_id = init_resp.headers.get("Mcp-Session-Id") or init_resp.headers.get("mcp-session-id")
    assert session_id is not None
    init_payload = await _read_body_payload(init_resp)
    headers["Mcp-Session-Id"] = session_id
    await c.post(
        MCP_PATH,
        headers=headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    return headers, init_payload


async def test_initialize_includes_configured_instance_name(gated_client: TestClient) -> None:
    _, init_payload = await _initialize_session(gated_client)
    server_info = init_payload["result"]["serverInfo"]
    assert server_info["name"] == "test-domovoy"


async def test_gated_session_only_sees_activate_in_tools_list(gated_client: TestClient) -> None:
    headers, _ = await _initialize_session(gated_client)
    list_resp = await gated_client.post(
        MCP_PATH,
        headers=headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    )
    payload = await _read_body_payload(list_resp)
    names = [t["name"] for t in payload["result"]["tools"]]
    assert names == ["activate"]


async def test_gated_session_rejects_real_tool_before_activation(gated_client: TestClient) -> None:
    headers, _ = await _initialize_session(gated_client)
    call_resp = await gated_client.post(
        MCP_PATH,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "list_apps", "arguments": {}},
        },
    )
    payload = await _read_body_payload(call_resp)
    inner = json.loads(payload["result"]["content"][0]["text"])
    assert "error" in inner
    assert "activate" in inner["error"].lower()


async def test_activate_unlocks_full_catalog(gated_client: TestClient) -> None:
    headers, _ = await _initialize_session(gated_client)

    activate_resp = await gated_client.post(
        MCP_PATH,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "activate", "arguments": {}},
        },
    )
    activate_payload = await _read_body_payload(activate_resp)
    inner = json.loads(activate_payload["result"]["content"][0]["text"])
    assert inner["success"] is True

    # tools/list now returns activate plus the real tools.
    list_resp = await gated_client.post(
        MCP_PATH,
        headers=headers,
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
    )
    list_payload = await _read_body_payload(list_resp)
    names = {t["name"] for t in list_payload["result"]["tools"]}
    assert names == {
        "activate",
        "list_apps",
        "get_app",
        "list_callbacks",
        "get_callback_history",
        "get_logs",
        "find_failing_apps",
        "get_engine_stats",
        "get_recent_reloads",
        "get_watchdog_history",
        "list_servent_entities",
        # Home-debugging tools
        "get_entity_state",
        "search_entities",
        "get_app_source",
        "list_webhooks",
        "get_recent_errors_summary",
        "get_entity_history",
        "reload",
        # MCP actions (fire_event is config-gated + off in default test tools)
        "list_app_actions",
        "invoke_app_action",
        "restart_app",
        "shutdown_engine",
    }

    # Real tool now succeeds.
    call_resp = await gated_client.post(
        MCP_PATH,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "list_apps", "arguments": {}},
        },
    )
    call_payload = await _read_body_payload(call_resp)
    inner = json.loads(call_payload["result"]["content"][0]["text"])
    assert inner == []  # _make_tools returns no apps


async def test_activate_is_idempotent(gated_client: TestClient) -> None:
    headers, _ = await _initialize_session(gated_client)
    for _ in range(3):
        resp = await gated_client.post(
            MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "activate", "arguments": {}},
            },
        )
        payload = await _read_body_payload(resp)
        inner = json.loads(payload["result"]["content"][0]["text"])
        assert inner["success"] is True


# --- app actions + fire_event over the transport ---


def _make_action_tools(*, allow_fire_event: bool = False) -> McpTools:
    """Build McpTools wired to one app that exposes a `set_house_mode` action."""
    from dataclasses import dataclass as _dataclass

    from domovoy.applications import EmptyAppConfig
    from domovoy.core.app_infra import AppStatus, AppWrapper

    @_dataclass
    class _Params:
        mode: str

    wrapper = AppWrapper(
        config=EmptyAppConfig(),
        app_name="house",
        filepath="/x.py",
        module_name="m",
        class_name="House",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs="House.house",
    )

    async def _set_mode(*, params: _Params) -> str:
        return f"House mode set to {params.mode}"

    wrapper.register_action("set_house_mode", _set_mode, description="Set the whole-house mode", params=_Params)

    async def _apps() -> dict[str, Any]:
        return {"house": wrapper}

    fire_seen: list[tuple[str, dict[str, Any]]] = []

    async def _fire(event: str, data: dict[str, Any]) -> None:
        fire_seen.append((event, data))

    return McpTools(
        get_all_apps_by_name=_apps,
        get_log_entries=lambda **_: [],
        fire_event_callable=_fire if allow_fire_event else None,
        allow_fire_event=allow_fire_event,
    )


@pytest.fixture
async def action_client():
    app = web.Application()
    attach_mcp(app, token="test-token", mcp_tools=_make_action_tools(), require_activation=False)
    async with TestClient(TestServer(app)) as c:
        yield c


@pytest.fixture
async def fire_event_client():
    app = web.Application()
    attach_mcp(
        app,
        token="test-token",
        mcp_tools=_make_action_tools(allow_fire_event=True),
        require_activation=False,
    )
    async with TestClient(TestServer(app)) as c:
        yield c


async def test_e2e_list_and_invoke_app_action(action_client: TestClient) -> None:
    import domovoy.core.app_infra as _ai

    headers, _ = await _initialize_session(action_client)

    with patch.object(_ai, "get_main_config", return_value=_FakeMainConfig()):
        list_resp = await action_client.post(
            MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "list_app_actions", "arguments": {}},
            },
        )
        inner = json.loads((await _read_body_payload(list_resp))["result"]["content"][0]["text"])
        assert inner["count"] == 1
        assert inner["actions"][0]["name"] == "set_house_mode"

        call_resp = await action_client.post(
            MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "invoke_app_action",
                    "arguments": {
                        "app_name": "house",
                        "action": "set_house_mode",
                        "args": {"mode": "away"},
                        "confirm": True,
                    },
                },
            },
        )
        inner = json.loads((await _read_body_payload(call_resp))["result"]["content"][0]["text"])
        assert inner["success"] is True
        assert inner["result"] == "House mode set to away"


async def test_e2e_fire_event_hidden_without_flag(action_client: TestClient) -> None:
    headers, _ = await _initialize_session(action_client)
    list_resp = await action_client.post(
        MCP_PATH,
        headers=headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    )
    names = {t["name"] for t in (await _read_body_payload(list_resp))["result"]["tools"]}
    assert "fire_event" not in names


async def test_e2e_fire_event_visible_and_invokable_with_flag(fire_event_client: TestClient) -> None:
    headers, _ = await _initialize_session(fire_event_client)

    list_resp = await fire_event_client.post(
        MCP_PATH,
        headers=headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    )
    names = {t["name"] for t in (await _read_body_payload(list_resp))["result"]["tools"]}
    assert "fire_event" in names

    call_resp = await fire_event_client.post(
        MCP_PATH,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "fire_event", "arguments": {"event": "goodnight", "confirm": True}},
        },
    )
    inner = json.loads((await _read_body_payload(call_resp))["result"]["content"][0]["text"])
    assert inner["success"] is True


class _FakeMainConfig:
    """Minimal get_main_config() stand-in for action invocation over HTTP."""

    def __init__(self) -> None:
        from domovoy.core.configuration import CallbackHistoryConfig

        self.callback_history = CallbackHistoryConfig()

    def get_timezone(self) -> Any:
        import pytz

        return pytz.UTC
