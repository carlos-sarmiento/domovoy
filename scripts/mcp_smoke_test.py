"""End-to-end smoke test for the Domovoy MCP server.

Exercises the full Streamable HTTP handshake and every exposed tool against a
running Domovoy instance. Assumes the server is already running on
http://127.0.0.1:8765 with auth_token=mcp-test-token-1234.

Run: uv run python scripts/mcp_smoke_test.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

import httpx

URL = os.environ.get("DOMOVOY_MCP_URL", "http://127.0.0.1:8765/mcp")
TOKEN = os.environ.get("DOMOVOY_MCP_TOKEN", "mcp-test-token-1234")
HEADERS_BASE = {"Accept": "application/json, text/event-stream"}


def _parse_response(body: str) -> dict[str, Any]:
    """Streamable HTTP can return raw JSON or an SSE-framed JSON envelope."""
    body = body.strip()
    if body.startswith("event:") or "data:" in body:
        for line in body.splitlines():
            if line.startswith("data:"):
                return json.loads(line.removeprefix("data:").strip())
    return json.loads(body)


async def _initialize(client: httpx.AsyncClient) -> str:
    headers = {**HEADERS_BASE, "Authorization": f"Bearer {TOKEN}"}
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "smoke", "version": "1"},
        },
    }
    resp = await client.post(URL, headers=headers, json=payload)
    assert resp.status_code == 200, f"initialize failed: {resp.status_code} {resp.text!r}"
    session_id = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
    assert session_id, f"no Mcp-Session-Id header in initialize response: {dict(resp.headers)}"

    # Send the required notifications/initialized
    init_done = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    headers["Mcp-Session-Id"] = session_id
    resp = await client.post(URL, headers=headers, json=init_done)
    # 202 Accepted is the typical response for a notification
    assert resp.status_code in (200, 202), f"initialized notification failed: {resp.status_code}"
    return session_id


async def _rpc(
    client: httpx.AsyncClient,
    session_id: str,
    method: str,
    params: dict[str, Any] | None = None,
    request_id: int = 100,
) -> dict[str, Any]:
    headers = {
        **HEADERS_BASE,
        "Authorization": f"Bearer {TOKEN}",
        "Mcp-Session-Id": session_id,
    }
    payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        payload["params"] = params
    resp = await client.post(URL, headers=headers, json=payload)
    assert resp.status_code == 200, f"{method} returned {resp.status_code}: {resp.text!r}"
    return _parse_response(resp.text)


def _content_payload(envelope: dict[str, Any]) -> Any:
    """Extract the JSON payload from a CallToolResult content list."""
    result = envelope["result"]
    items = result.get("content", [])
    assert items, f"no content in tool result: {envelope}"
    text = items[0]["text"]
    return json.loads(text)


async def main() -> int:  # noqa: C901, PLR0915
    failures: list[str] = []
    check_count = [0]  # Use a list to allow mutation inside nested function

    def check(name: str, ok: bool, detail: str = "") -> None:
        check_count[0] += 1
        marker = "OK" if ok else "FAIL"
        print(f"  [{marker}] {name}{(': ' + detail) if detail else ''}")
        if not ok:
            failures.append(name)

    async with httpx.AsyncClient(timeout=10.0) as client:
        # ------- Auth -------
        print("\n=== Auth ===")
        resp = await client.post(URL, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        check("POST without token returns 401", resp.status_code == 401, f"got {resp.status_code}")
        resp = await client.post(
            URL,
            headers={**HEADERS_BASE, "Authorization": "Bearer wrong-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        check("POST with wrong token returns 401", resp.status_code == 401, f"got {resp.status_code}")
        resp = await client.get(URL)
        check("GET without token returns 401", resp.status_code == 401, f"got {resp.status_code}")
        resp = await client.delete(URL)
        check("DELETE without token returns 401", resp.status_code == 401, f"got {resp.status_code}")

        # ------- Handshake -------
        print("\n=== Handshake ===")
        session_id = await _initialize(client)
        check("Streamable HTTP handshake completes", True, f"session_id={session_id[:8]}…")

        # ------- Activation gate (progressive disclosure) -------
        print("\n=== Activation gate ===")
        envelope = await _rpc(client, session_id, "tools/list")
        pre_names = [t["name"] for t in envelope["result"]["tools"]]
        check("pre-activation tools/list returns only `activate`", pre_names == ["activate"], f"got {pre_names}")

        envelope = await _rpc(client, session_id, "tools/call", {"name": "activate", "arguments": {}})
        result = _content_payload(envelope)
        check("activate succeeds", isinstance(result, dict) and result.get("success") is True, json.dumps(result))

        # ------- tools/list (after activation) -------
        print("\n=== tools/list (post-activation) ===")
        envelope = await _rpc(client, session_id, "tools/list")
        names = [t["name"] for t in envelope["result"]["tools"]]
        expected = {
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
            "reload",
            "restart_app",
            "shutdown_engine",
            # Home-debugging tools
            "get_entity_state",
            "search_entities",
            "get_app_source",
            "list_webhooks",
            "get_recent_errors_summary",
            "get_entity_history",
            # App actions
            "list_app_actions",
            "invoke_app_action",
        }
        check("All expected tools present", expected <= set(names), f"got {sorted(names)}")
        check("tail_logs deliberately absent", "tail_logs" not in names)
        # fire_event is config-gated: absent unless webapi.mcp.enable_fire_event is true.
        check("fire_event absent by default (config-gated)", "fire_event" not in names)

        # ------- Read-only tools -------
        print("\n=== Read-only tools ===")
        envelope = await _rpc(client, session_id, "tools/call", {"name": "list_apps", "arguments": {}})
        apps = _content_payload(envelope)
        check(
            "list_apps returns a list", isinstance(apps, list), f"len={len(apps) if isinstance(apps, list) else 'n/a'}"
        )
        running_app_names = [a["app_name"] for a in apps if a.get("status") == "running"]
        print(f"        running apps: {running_app_names}")

        envelope = await _rpc(client, session_id, "tools/call", {"name": "get_engine_stats", "arguments": {}})
        stats = _content_payload(envelope)
        check(
            "get_engine_stats has app_counts_by_status",
            isinstance(stats, dict) and "app_counts_by_status" in stats,
            json.dumps(stats),
        )

        envelope = await _rpc(client, session_id, "tools/call", {"name": "find_failing_apps", "arguments": {}})
        failing = _content_payload(envelope)
        check(
            "find_failing_apps returns a list",
            isinstance(failing, list),
            f"len={len(failing) if isinstance(failing, list) else 'n/a'}",
        )

        envelope = await _rpc(client, session_id, "tools/call", {"name": "get_logs", "arguments": {"limit": 5}})
        logs = _content_payload(envelope)
        check(
            "get_logs returns a list", isinstance(logs, list), f"len={len(logs) if isinstance(logs, list) else 'n/a'}"
        )

        # get_logs with bad level → ValueError surfaces as error envelope
        envelope = await _rpc(client, session_id, "tools/call", {"name": "get_logs", "arguments": {"level": "loud"}})
        # The MCP SDK enforces inputSchema (level enum) BEFORE dispatch; expect either
        # an isError result or a JSON-RPC error reply.
        is_input_validation_error = "error" in envelope or envelope.get("result", {}).get("isError") is True
        check(
            "get_logs(level='loud') is rejected (schema enum or runtime ValueError)",
            is_input_validation_error,
            json.dumps(envelope)[:120],
        )

        if running_app_names:
            target = running_app_names[0]
            envelope = await _rpc(
                client, session_id, "tools/call", {"name": "get_app", "arguments": {"app_name": target}}
            )
            app_detail = _content_payload(envelope)
            check(
                f"get_app({target!r}) returns dict with callback_counts",
                isinstance(app_detail, dict) and "callback_counts" in app_detail,
            )

            envelope = await _rpc(
                client, session_id, "tools/call", {"name": "list_callbacks", "arguments": {"app_name": target}}
            )
            callbacks = _content_payload(envelope)
            check(f"list_callbacks({target!r}) returns a list", isinstance(callbacks, list))

            # get_callback_history for the first callback (if any) returns a record set
            first_cb_id = callbacks[0]["id"] if isinstance(callbacks, list) and callbacks else "event-none"
            envelope = await _rpc(
                client,
                session_id,
                "tools/call",
                {"name": "get_callback_history", "arguments": {"app_name": target, "callback_id": first_cb_id}},
            )
            history = _content_payload(envelope)
            check(
                f"get_callback_history({target!r}, {first_cb_id!r}) returns record set",
                isinstance(history, dict) and "records" in history and "callback_found" in history,
                json.dumps(history),
            )

        # get_app for unknown name returns None (serializes as JSON null)
        envelope = await _rpc(
            client, session_id, "tools/call", {"name": "get_app", "arguments": {"app_name": "no-such-app"}}
        )
        unknown = _content_payload(envelope)
        check("get_app(unknown) returns null", unknown is None)

        # list_app_actions returns the exposed-action inventory.
        envelope = await _rpc(client, session_id, "tools/call", {"name": "list_app_actions", "arguments": {}})
        actions = _content_payload(envelope)
        check(
            "list_app_actions returns {count, actions}",
            isinstance(actions, dict) and "count" in actions and "actions" in actions,
            json.dumps(actions)[:120],
        )

        # ------- Mutations: restart_app -------
        print("\n=== Mutations ===")
        envelope = await _rpc(
            client,
            session_id,
            "tools/call",
            {"name": "restart_app", "arguments": {"app_name": "no-such-app", "confirm": True}},
        )
        result = _content_payload(envelope)
        check(
            "restart_app(unknown) returns success=False with 'not found'",
            isinstance(result, dict)
            and result.get("success") is False
            and "not found" in result.get("message", "").lower(),
            json.dumps(result),
        )

        if running_app_names:
            target = running_app_names[0]
            envelope = await _rpc(
                client,
                session_id,
                "tools/call",
                {"name": "restart_app", "arguments": {"app_name": target, "confirm": True}},
            )
            result = _content_payload(envelope)
            check(
                f"restart_app({target!r}) returns success=True",
                isinstance(result, dict) and result.get("success") is True,
                json.dumps(result),
            )

        # invoke_app_action guards — confirm required, unknown app rejected.
        envelope = await _rpc(
            client,
            session_id,
            "tools/call",
            {"name": "invoke_app_action", "arguments": {"app_name": "x", "action": "y"}},
        )
        result = _content_payload(envelope)
        check(
            "invoke_app_action without confirm refuses",
            isinstance(result, dict) and result.get("success") is False and "confirm" in result.get("message", ""),
            json.dumps(result)[:120],
        )
        envelope = await _rpc(
            client,
            session_id,
            "tools/call",
            {"name": "invoke_app_action", "arguments": {"app_name": "no-such-app", "action": "y", "confirm": True}},
        )
        result = _content_payload(envelope)
        check(
            "invoke_app_action(unknown app) returns structured error",
            isinstance(result, dict) and result.get("success") is False and result.get("code") == "unknown_app",
            json.dumps(result)[:120],
        )

        # fire_event is config-gated off in the smoke config → disabled response.
        envelope = await _rpc(
            client,
            session_id,
            "tools/call",
            {"name": "fire_event", "arguments": {"event": "x", "confirm": True}},
        )
        result = _content_payload(envelope)
        check(
            "fire_event disabled when config flag is off",
            isinstance(result, dict) and result.get("success") is False and "disabled" in result.get("message", ""),
            json.dumps(result)[:120],
        )

        # ------- Mutations: shutdown_engine -------
        envelope = await _rpc(
            client, session_id, "tools/call", {"name": "shutdown_engine", "arguments": {"confirm": False}}
        )
        result = _content_payload(envelope)
        check(
            "shutdown_engine(confirm=False) refuses",
            isinstance(result, dict)
            and result.get("success") is False
            and "confirm" in result.get("message", "").lower(),
            json.dumps(result),
        )

        # Final test — actually shut down the engine
        envelope = await _rpc(
            client, session_id, "tools/call", {"name": "shutdown_engine", "arguments": {"confirm": True}}
        )
        result = _content_payload(envelope)
        check(
            "shutdown_engine(confirm=True) initiates",
            isinstance(result, dict) and result.get("success") is True,
            json.dumps(result),
        )

    print("\n=== Summary ===")
    executed = check_count[0]
    # Expected: 23 checks with no running apps, 27 checks with running apps
    if executed not in (23, 27):
        print(
            f"WARN: {executed} checks executed (expected 23 or 27); "
            "conditional checks for running apps may have skipped"
        )
    else:
        print(f"{executed} of 27 possible checks executed")
    if failures:
        print(f"FAIL: {len(failures)} check(s) failed:")
        for name in failures:
            print(f"  - {name}")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
