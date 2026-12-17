"""Validate that MCP `get_logs` returns the same entries that hit the disk.

Procedure:
1. Read the file written by the FileLoggingHandler.
2. Call MCP `get_logs(level=TRACE, limit=...)` filtered to the torture app.
3. For every marker emitted by `tests/fixtures/torture_app/logging_torture_apps.py`, verify it is
   present in BOTH the file and the MCP response, with the same level
   classification.

Assumes Domovoy is already running on http://127.0.0.1:8765 with
auth_token=mcp-test-token-1234, and `/tmp/domovoy-logging-torture.log`
holds the file output.

Run: uv run python scripts/mcp_logs_parity_test.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

URL = os.environ.get("DOMOVOY_MCP_URL", "http://127.0.0.1:8765/mcp")
TOKEN = os.environ.get("DOMOVOY_MCP_TOKEN", "mcp-test-token-1234")
LOGFILE = Path("/tmp/domovoy-logging-torture.log")
HEADERS_BASE = {"Accept": "application/json, text/event-stream"}

# (level_name, marker_substring)
EXPECTED = [
    ("TRACE", "LOGTORTURE-TRACE-MARKER"),
    ("DEBUG", "LOGTORTURE-DEBUG-MARKER"),
    ("INFO", "LOGTORTURE-INFO-MARKER"),
    ("WARNING", "LOGTORTURE-WARNING-MARKER"),
    ("ERROR", "LOGTORTURE-ERROR-MARKER"),
    ("CRITICAL", "LOGTORTURE-CRITICAL-MARKER"),
    ("INFO", "LOGTORTURE-INFO-FORMAT user=alice count=42"),
    ("WARNING", "LOGTORTURE-WARNING-MULTI line1"),
    ("INFO", "LOGTORTURE-DONE"),
]


def _parse_response(body: str) -> dict[str, Any]:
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
            "clientInfo": {"name": "parity", "version": "1"},
        },
    }
    resp = await client.post(URL, headers=headers, json=payload)
    resp.raise_for_status()
    session_id = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
    assert session_id, "no Mcp-Session-Id header"

    headers["Mcp-Session-Id"] = session_id
    await client.post(
        URL, headers=headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    # Activate the gated catalog so subsequent tools/call requests are accepted.
    await client.post(
        URL, headers=headers,
        json={
            "jsonrpc": "2.0", "id": 99, "method": "tools/call",
            "params": {"name": "activate", "arguments": {}},
        },
    )
    return session_id


async def _call_tool(
    client: httpx.AsyncClient, session_id: str, name: str, arguments: dict[str, Any]
) -> Any:
    headers = {
        **HEADERS_BASE,
        "Authorization": f"Bearer {TOKEN}",
        "Mcp-Session-Id": session_id,
    }
    resp = await client.post(
        URL, headers=headers,
        json={
            "jsonrpc": "2.0", "id": 100,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    resp.raise_for_status()
    envelope = _parse_response(resp.text)
    items = envelope["result"]["content"]
    return json.loads(items[0]["text"])


async def main() -> int:  # noqa: C901, PLR0915
    if not LOGFILE.exists():
        print(f"FAIL: log file {LOGFILE} does not exist — is Domovoy running with the trace config?")
        return 1

    file_contents = LOGFILE.read_text()
    file_lines = file_contents.splitlines()

    async with httpx.AsyncClient(timeout=10.0) as client:
        session_id = await _initialize(client)

        # Pull a generous chunk from MCP. The torture app is named
        # "logging_torture"; the per-record app_name attribute set by the
        # framework looks like "<ClassName>.<app_name>" (e.g. "LoggingTortureApp.logging_torture")
        # — get_logs's app_name filter does both exact and suffix matching so
        # plain "logging_torture" should work.
        mcp_logs = await _call_tool(
            client, session_id, "get_logs",
            {"app_name": "logging_torture", "level": "TRACE", "limit": 1000},
        )
        # Also pull a totally unfiltered slice so we can see what's in the buffer
        # at all (helps debugging).
        mcp_all = await _call_tool(
            client, session_id, "get_logs",
            {"level": "TRACE", "limit": 1000},
        )

    print(f"\n=== File: {LOGFILE} — {len(file_lines)} lines ===")
    print(f"=== MCP get_logs(app_name='logging_torture', level=TRACE) — {len(mcp_logs)} entries ===")
    print(f"=== MCP get_logs(level=TRACE, all) — {len(mcp_all)} entries ===")

    failures: list[tuple[str, str, str]] = []  # (marker, where_missing, detail)

    print("\n=== Marker parity (file vs MCP) ===")
    for level, marker in EXPECTED:
        in_file = any(marker in line for line in file_lines)
        # Look at both the app-filtered and the unfiltered MCP slice — if the
        # entry is in the buffer at all, the unfiltered call should see it.
        mcp_app_match = next(
            (e for e in mcp_logs if marker in e.get("message", "")),
            None,
        )
        mcp_any_match = next(
            (e for e in mcp_all if marker in e.get("message", "")),
            None,
        )

        file_marker = "✓" if in_file else "✗"
        mcp_app_marker = "✓" if mcp_app_match else "✗"
        mcp_any_marker = "✓" if mcp_any_match else "✗"
        level_match = (
            mcp_app_match is not None and mcp_app_match.get("level") == level
        )
        level_marker = "✓" if level_match else ("─" if mcp_app_match is None else "✗")

        print(f"  [{level:8s}] file={file_marker}  mcp(app)={mcp_app_marker}  "
              f"mcp(any)={mcp_any_marker}  level={level_marker}  {marker}")

        if not in_file:
            failures.append((marker, "file", f"expected level {level}"))
        if not mcp_app_match:
            if mcp_any_match:
                failures.append((marker, "mcp(app-filter)",
                                 f"present in unfiltered MCP at level {mcp_any_match.get('level')!r} "
                                 f"but app-filter dropped it"))
            else:
                failures.append((marker, "mcp(buffer)",
                                 f"absent from MCP entirely; ring buffer level filter may be dropping it"))
        elif not level_match:
            failures.append((marker, "level-mismatch",
                             f"file expected {level}, MCP has {mcp_app_match.get('level')!r}"))

    print("\n=== Summary ===")
    if failures:
        print(f"FAIL: {len(failures)} discrepancy/discrepancies found:")
        for marker, where, detail in failures:
            print(f"  - {marker}")
            print(f"      missing/wrong in: {where}")
            print(f"      {detail}")
        return 1
    print("All log markers present in both file and MCP, with matching levels.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
