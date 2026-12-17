"""Tests for ``domovoy status / logs / restart / reload / callbacks`` CLI.

Coverage:
  - Connection resolution: config.yml auto-discovery, --url / --token overrides
  - ``status``: table rendered, exit-0 for all-healthy, exit-1 when any FAILED
  - ``logs``: snapshot query with app/level/limit/contains filters; JSON output
  - ``logs --follow``: SSE stream consumed, auth header sent as ?token= param,
    connection errors produce clean messages
  - ``restart``: restartApp mutation called, success/failure exit codes
  - ``reload``: reloadApp and reloadFile mutations, structured outcome printed
  - ``callbacks``: per-app callback listing, JSON output
  - Auth: Authorization header sent, 401/403 produce clean messages (no traceback)
  - Server down: clean "Cannot connect" message, no traceback
  - GraphQL errors: clean message, no traceback
  - ``_maybe_resolve_secret_token``: plain string, SecretRef dict, None, unknown shape
  - CLI wiring: argparse subcommands registered and dispatch to handlers
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import domovoy.cli_ops as ops_module
from domovoy.cli import main
from domovoy.cli_ops import (
    OpsClientError,
    _graphql_request,
    _healthz_request,
    _maybe_resolve_secret_token,
    _process_sse_event,
    _resolve_connection,
    run_callbacks,
    run_explain,
    run_logs,
    run_reload,
    run_restart,
    run_status,
)


# ---------------------------------------------------------------------------
# Helpers: in-process HTTP test server
# ---------------------------------------------------------------------------


class _RequestCapture:
    """Thread-safe capture of incoming requests and configurable responses."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._response_queue: list[tuple[int, dict[str, str], bytes]] = []
        self._default: tuple[int, dict[str, str], bytes] = (200, {"Content-Type": "application/json"}, b"{}")

    def enqueue(self, status: int, headers: dict[str, str], body: bytes | str) -> None:
        if isinstance(body, str):
            body = body.encode()
        self._response_queue.append((status, headers, body))

    def enqueue_json(self, payload: Any, status: int = 200) -> None:
        self.enqueue(status, {"Content-Type": "application/json"}, json.dumps(payload))

    def pop_response(self) -> tuple[int, dict[str, str], bytes]:
        if self._response_queue:
            return self._response_queue.pop(0)
        return self._default

    def set_default(self, status: int, headers: dict[str, str], body: bytes | str) -> None:
        if isinstance(body, str):
            body = body.encode()
        self._default = (status, headers, body)


def _make_server(capture: _RequestCapture) -> tuple[HTTPServer, str]:
    """Start a local HTTP server and return (server, base_url)."""

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length) if length else b""
            capture.requests.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": body,
                },
            )
            status, headers, resp_body = capture.pop_response()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        def do_GET(self) -> None:
            capture.requests.append(
                {
                    "method": "GET",
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": b"",
                },
            )
            status, headers, resp_body = capture.pop_response()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        def log_message(self, fmt: str, *args: Any) -> None:  # type: ignore[override]  # noqa: ARG002
            pass  # Suppress server log noise in test output

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def _start_server(capture: _RequestCapture, num_requests: int = 1) -> tuple[HTTPServer, str]:
    """Start a server that handles ``num_requests`` requests."""

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length) if length else b""
            capture.requests.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": body,
                },
            )
            status, headers, resp_body = capture.pop_response()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        def do_GET(self) -> None:
            capture.requests.append(
                {
                    "method": "GET",
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": b"",
                },
            )
            status, headers, resp_body = capture.pop_response()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        def log_message(self, fmt: str, *args: Any) -> None:  # type: ignore[override]  # noqa: ARG002
            pass

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]

    def _serve() -> None:
        for _ in range(num_requests):
            server.handle_request()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------------------
# _resolve_connection
# ---------------------------------------------------------------------------


def test_resolve_connection_defaults_when_no_config(tmp_path: Any) -> None:
    """Falls back to 127.0.0.1:8081 when config.yml is absent."""
    base_url, token = _resolve_connection(str(tmp_path / "missing.yml"), None, None)
    assert base_url == "http://127.0.0.1:8081"
    assert token is None


def test_resolve_connection_url_override_wins(tmp_path: Any) -> None:
    """--url overrides config.yml."""
    cfg = tmp_path / "config.yml"
    cfg.write_text("webapi:\n  port: 9000\n  address: 10.0.0.1\n  auth_token: old-token\n")
    base_url, token = _resolve_connection(str(cfg), "http://example.com:1234", None)
    assert base_url == "http://example.com:1234"


def test_resolve_connection_token_override_wins(tmp_path: Any) -> None:
    """--token overrides config.yml token."""
    cfg = tmp_path / "config.yml"
    cfg.write_text("webapi:\n  auth_token: config-token\n")
    _, token = _resolve_connection(str(cfg), None, "override-token")
    assert token == "override-token"


def test_resolve_connection_reads_config(tmp_path: Any) -> None:
    """Reads address/port/auth_token from config.yml."""
    cfg = tmp_path / "config.yml"
    cfg.write_text("webapi:\n  port: 9999\n  address: 192.168.1.1\n  auth_token: secret-tok\n")
    base_url, token = _resolve_connection(str(cfg), None, None)
    assert "9999" in base_url
    assert "192.168.1.1" in base_url
    assert token == "secret-tok"


def test_resolve_connection_strips_trailing_slash(tmp_path: Any) -> None:
    base_url, _ = _resolve_connection(str(tmp_path / "missing.yml"), "http://host:8081/", None)
    assert not base_url.endswith("/")


# ---------------------------------------------------------------------------
# _maybe_resolve_secret_token
# ---------------------------------------------------------------------------


def test_secret_token_plain_string() -> None:
    assert _maybe_resolve_secret_token("abc", "config.yml", {}) == "abc"


def test_secret_token_none() -> None:
    assert _maybe_resolve_secret_token(None, "config.yml", {}) is None


def test_secret_token_unknown_shape() -> None:
    # A dict without "secret" key is ignored safely
    assert _maybe_resolve_secret_token({"key": "val"}, "config.yml", {}) is None


def test_secret_token_no_secrets_file(tmp_path: Any) -> None:
    # SecretRef-style dict but no secrets config → None (no crash)
    result = _maybe_resolve_secret_token({"secret": "tok"}, str(tmp_path / "c.yml"), {})
    assert result is None


# ---------------------------------------------------------------------------
# graphql_request — HTTP-level tests
# ---------------------------------------------------------------------------


def test_graphql_request_sends_bearer_header() -> None:
    capture = _RequestCapture()
    capture.enqueue_json({"data": {"ok": True}})
    server, base_url = _start_server(capture, num_requests=1)

    try:
        result = _graphql_request(base_url, "my-token", "{ applications { appName } }")
    finally:
        server.server_close()

    assert len(capture.requests) == 1
    req = capture.requests[0]
    assert req["headers"].get("Authorization") == "Bearer my-token"
    assert result == {"ok": True}


def test_graphql_request_401_raises_client_error() -> None:
    capture = _RequestCapture()
    capture.enqueue(401, {"Content-Type": "text/plain"}, b"Unauthorized")
    server, base_url = _start_server(capture, num_requests=1)

    try:
        with pytest.raises(OpsClientError, match="Authentication failed"):
            _graphql_request(base_url, "bad-token", "{ applications { appName } }")
    finally:
        server.server_close()


def test_graphql_request_server_down_raises_client_error() -> None:
    # Nothing listening on this port
    with pytest.raises(OpsClientError, match="Cannot connect"):
        _graphql_request("http://127.0.0.1:19999", None, "{ applications { appName } }", timeout=1.0)


def test_graphql_request_graphql_errors_raises_client_error() -> None:
    capture = _RequestCapture()
    capture.enqueue_json({"errors": [{"message": "Unknown field foo"}]})
    server, base_url = _start_server(capture, num_requests=1)

    try:
        with pytest.raises(OpsClientError, match="GraphQL error"):
            _graphql_request(base_url, None, "{ bad }")
    finally:
        server.server_close()


# ---------------------------------------------------------------------------
# _healthz_request
# ---------------------------------------------------------------------------


def test_healthz_request_returns_json() -> None:
    capture = _RequestCapture()
    capture.enqueue_json({"status": "ok", "uptime_s": 42.0, "version": "0.1", "hass_connected": True})
    server, base_url = _start_server(capture, num_requests=1)

    try:
        result = _healthz_request(base_url)
    finally:
        server.server_close()

    assert result["status"] == "ok"
    req = capture.requests[0]
    assert req["path"] == "/healthz"


def test_healthz_server_down_raises_client_error() -> None:
    with pytest.raises(OpsClientError, match="Cannot connect"):
        _healthz_request("http://127.0.0.1:19998", timeout=0.5)


# ---------------------------------------------------------------------------
# run_status
# ---------------------------------------------------------------------------

_APPS_RESPONSE = {
    "data": {
        "applications": [
            {
                "appName": "heating",
                "className": "HeatingApp",
                "status": "RUNNING",
                "callbacks": {"count": 3},
                "logs": {"nodes": []},
            },
            {
                "appName": "lights",
                "className": "LightsApp",
                "status": "FAILED",
                "callbacks": {"count": 0},
                "logs": {
                    "nodes": [
                        {
                            "timestamp": "2026-07-03T10:00:00.000000",
                            "message": "initialize() crashed",
                        },
                    ],
                },
            },
        ],
    },
}

_HEALTHZ_RESPONSE = {
    "status": "degraded",
    "uptime_s": 60.0,
    "version": "1.0.0",
    "hass_connected": True,
    "apps": {"running": 1, "failed": 1, "total": 2},
}


def test_run_status_exit_one_when_failed(tmp_path: Any, capsys: Any) -> None:
    """Exit code 1 when any app is FAILED."""
    capture = _RequestCapture()
    capture.enqueue_json(_HEALTHZ_RESPONSE)  # GET /healthz
    capture.enqueue_json(_APPS_RESPONSE)  # POST /graphql
    server, base_url = _start_server(capture, num_requests=2)

    try:
        rc = run_status("config.yml", base_url, "tok")
    finally:
        server.server_close()

    assert rc == 1
    out = capsys.readouterr().out
    assert "heating" in out
    assert "lights" in out
    assert "*FAILED" in out


def test_run_status_exit_zero_when_all_running(tmp_path: Any, capsys: Any) -> None:
    """Exit code 0 when no apps are FAILED."""
    all_ok = {
        "data": {
            "applications": [
                {
                    "appName": "myapp",
                    "className": "MyApp",
                    "status": "RUNNING",
                    "callbacks": {"count": 2},
                    "logs": {"nodes": []},
                },
            ],
        },
    }
    capture = _RequestCapture()
    capture.enqueue_json(_HEALTHZ_RESPONSE)
    capture.enqueue_json(all_ok)
    server, base_url = _start_server(capture, num_requests=2)

    try:
        rc = run_status("config.yml", base_url, "tok")
    finally:
        server.server_close()

    assert rc == 0
    out = capsys.readouterr().out
    assert "myapp" in out
    assert "*FAILED" not in out


def test_run_status_json_output(tmp_path: Any, capsys: Any) -> None:
    capture = _RequestCapture()
    capture.enqueue_json(_HEALTHZ_RESPONSE)
    capture.enqueue_json(_APPS_RESPONSE)
    server, base_url = _start_server(capture, num_requests=2)

    try:
        rc = run_status("config.yml", base_url, "tok", json_out=True)
    finally:
        server.server_close()

    assert rc == 1  # FAILED present
    data = json.loads(capsys.readouterr().out)
    assert "apps" in data
    assert len(data["apps"]) == 2


def test_run_status_server_down_returns_2(capsys: Any) -> None:
    rc = run_status("config.yml", "http://127.0.0.1:19997", "tok")
    assert rc == 2
    err = capsys.readouterr().err
    assert "Cannot connect" in err or "Error" in err


def test_run_status_auth_failure_returns_2(capsys: Any) -> None:
    capture = _RequestCapture()
    capture.enqueue(200, {"Content-Type": "application/json"}, json.dumps(_HEALTHZ_RESPONSE))
    capture.enqueue(401, {"Content-Type": "text/plain"}, b"Unauthorized")
    server, base_url = _start_server(capture, num_requests=2)

    try:
        rc = run_status("config.yml", base_url, "bad-token")
    finally:
        server.server_close()

    assert rc == 2
    err = capsys.readouterr().err
    assert "Authentication" in err or "Error" in err


# ---------------------------------------------------------------------------
# logs — snapshot mode
# ---------------------------------------------------------------------------

_LOGS_RESPONSE = {
    "data": {
        "logs": {
            "nodes": [
                {
                    "timestamp": "2026-07-03T10:00:01.000000",
                    "level": "ERROR",
                    "appName": "heating",
                    "message": "Something went wrong",
                },
                {
                    "timestamp": "2026-07-03T10:00:00.000000",
                    "level": "INFO",
                    "appName": "heating",
                    "message": "App started",
                },
            ],
            "count": 2,
        },
    },
}


def test_run_logs_prints_entries(capsys: Any) -> None:
    capture = _RequestCapture()
    capture.enqueue_json(_LOGS_RESPONSE)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_logs("config.yml", base_url, "tok", app="heating", level="INFO", limit=50)
    finally:
        server.server_close()

    assert rc == 0
    out = capsys.readouterr().out
    assert "heating" in out
    assert "Something went wrong" in out


def test_run_logs_contains_filter(capsys: Any) -> None:
    """contains= filter is applied client-side."""
    capture = _RequestCapture()
    capture.enqueue_json(_LOGS_RESPONSE)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_logs("config.yml", base_url, "tok", contains="started")
    finally:
        server.server_close()

    assert rc == 0
    out = capsys.readouterr().out
    # "Something went wrong" must be filtered out, "App started" must be shown
    assert "App started" in out
    assert "Something went wrong" not in out


def test_run_logs_json_output(capsys: Any) -> None:
    capture = _RequestCapture()
    capture.enqueue_json(_LOGS_RESPONSE)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_logs("config.yml", base_url, "tok", json_out=True)
    finally:
        server.server_close()

    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data) == 2


def test_run_logs_invalid_level(capsys: Any) -> None:
    rc = run_logs("config.yml", "http://127.0.0.1:8081", None, level="BOGUS")
    assert rc == 2
    assert "TRACE" in capsys.readouterr().err


def test_run_logs_sends_auth_header() -> None:
    capture = _RequestCapture()
    capture.enqueue_json(_LOGS_RESPONSE)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        run_logs("config.yml", base_url, "my-token")
    finally:
        server.server_close()

    req = capture.requests[0]
    assert req["headers"].get("Authorization") == "Bearer my-token"


def test_run_logs_graphql_query_includes_variables() -> None:
    """Level and appName variables are serialised into the request body."""
    capture = _RequestCapture()
    capture.enqueue_json(_LOGS_RESPONSE)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        run_logs("config.yml", base_url, None, app="myapp", level="ERROR", limit=10)
    finally:
        server.server_close()

    body = json.loads(capture.requests[0]["body"])
    assert body["variables"]["appName"] == "myapp"
    assert body["variables"]["level"] == "ERROR"
    assert body["variables"]["limit"] == 10


# ---------------------------------------------------------------------------
# run_logs --follow (SSE stream)
# ---------------------------------------------------------------------------


def _make_sse_server(events: list[str]) -> tuple[HTTPServer, str]:
    """Serve a finite SSE stream and close the connection after all events."""

    class _SseHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = "".join(events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:  # type: ignore[override]  # noqa: ARG002
            pass

    server = HTTPServer(("127.0.0.1", 0), _SseHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def test_logs_follow_emits_entries(capsys: Any) -> None:
    entry_json = json.dumps(
        {
            "timestamp": "2026-07-03T10:00:00",
            "level": "INFO",
            "app_name": "heating",
            "message": "Thermostat on",
        },
    )
    sse_data = f"data: {entry_json}\n\n"
    server, base_url = _make_sse_server([sse_data])

    try:
        rc = run_logs("config.yml", base_url, "tok", follow=True)
    finally:
        server.server_close()

    assert rc == 0
    out = capsys.readouterr().out
    assert "Thermostat on" in out
    assert "heating" in out


def test_logs_follow_sends_token_as_query_param() -> None:
    """Token is passed as ?token= (for EventSource compat)."""
    captured_paths: list[str] = []

    class _SseHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            captured_paths.append(self.path)
            body = b""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:  # type: ignore[override]  # noqa: ARG002
            pass

    server = HTTPServer(("127.0.0.1", 0), _SseHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()

    try:
        run_logs("config.yml", f"http://127.0.0.1:{port}", "secret-tok", follow=True)
    finally:
        server.server_close()

    assert len(captured_paths) == 1
    assert "token=secret-tok" in captured_paths[0]


def test_logs_follow_server_down_returns_2(capsys: Any) -> None:
    rc = run_logs("config.yml", "http://127.0.0.1:19996", "tok", follow=True)
    assert rc == 2
    err = capsys.readouterr().err
    assert "Cannot connect" in err or "Error" in err


def test_logs_follow_401_returns_2(capsys: Any) -> None:
    capture = _RequestCapture()
    capture.enqueue(401, {"Content-Type": "text/plain"}, b"Unauthorized")
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_logs("config.yml", base_url, "bad", follow=True)
    finally:
        server.server_close()

    assert rc == 2
    err = capsys.readouterr().err
    assert "Authentication" in err


def test_logs_follow_404_explains_log_stream_disabled(capsys: Any) -> None:
    capture = _RequestCapture()
    capture.enqueue(404, {"Content-Type": "text/plain"}, b"Not Found")
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_logs("config.yml", base_url, None, follow=True)
    finally:
        server.server_close()

    assert rc == 2
    err = capsys.readouterr().err
    assert "log_stream.enabled" in err


# ---------------------------------------------------------------------------
# _process_sse_event
# ---------------------------------------------------------------------------


def test_process_sse_event_plain_data(capsys: Any) -> None:
    entry = json.dumps({"timestamp": "2026-07-03T10:00:00", "level": "INFO", "app_name": "a", "message": "hello"})
    _process_sse_event(f"data: {entry}\n\n")
    out = capsys.readouterr().out
    assert "hello" in out
    assert "[a]" in out


def test_process_sse_event_drop_notice(capsys: Any) -> None:
    _process_sse_event('event: dropped\ndata: {"type":"dropped_log_entries","dropped_count":5}\n\n')
    out = capsys.readouterr().out
    assert "dropped" in out


def test_process_sse_event_keepalive_no_output(capsys: Any) -> None:
    _process_sse_event(": keepalive\n\n")
    out = capsys.readouterr().out
    assert out == ""


def test_process_sse_event_invalid_json_no_crash(capsys: Any) -> None:
    # Should not raise
    _process_sse_event("data: not-json\n\n")


# ---------------------------------------------------------------------------
# run_restart
# ---------------------------------------------------------------------------


def test_run_restart_success(capsys: Any) -> None:
    payload = {
        "data": {
            "restartApp": {
                "success": True,
                "message": "restarted",
                "appName": "heating",
                "status": "RUNNING",
            },
        },
    }
    capture = _RequestCapture()
    capture.enqueue_json(payload)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_restart("config.yml", base_url, "tok", "heating")
    finally:
        server.server_close()

    assert rc == 0
    out = capsys.readouterr().out
    assert "heating" in out
    assert "RUNNING" in out


def test_run_restart_failure_exits_1(capsys: Any) -> None:
    payload = {
        "data": {
            "restartApp": {
                "success": False,
                "message": "not found",
                "appName": "missing",
                "status": None,
            },
        },
    }
    capture = _RequestCapture()
    capture.enqueue_json(payload)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_restart("config.yml", base_url, "tok", "missing")
    finally:
        server.server_close()

    assert rc == 1
    err = capsys.readouterr().err
    assert "failed" in err.lower() or "missing" in err


def test_run_restart_sends_auth_header() -> None:
    payload = {"data": {"restartApp": {"success": True, "message": "", "appName": "a", "status": "RUNNING"}}}
    capture = _RequestCapture()
    capture.enqueue_json(payload)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        run_restart("config.yml", base_url, "tok-123", "a")
    finally:
        server.server_close()

    req = capture.requests[0]
    assert req["headers"].get("Authorization") == "Bearer tok-123"


def test_run_restart_server_down_returns_2(capsys: Any) -> None:
    rc = run_restart("config.yml", "http://127.0.0.1:19995", "tok", "app")
    assert rc == 2


# ---------------------------------------------------------------------------
# run_reload
# ---------------------------------------------------------------------------

_RELOAD_RESP = {
    "data": {
        "reloadApp": {
            "success": True,
            "message": "ok",
            "event": {
                "outcome": "ok",
                "summary": "Reload ok: 1 app",
                "appsStarted": ["heating"],
                "appsTerminated": ["heating"],
                "firstErrorLine": None,
                "oldCodeStillRunning": False,
                "durationMs": 123.4,
            },
        },
    },
}


def test_run_reload_app_success(capsys: Any) -> None:
    capture = _RequestCapture()
    capture.enqueue_json(_RELOAD_RESP)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_reload("config.yml", base_url, "tok", "heating")
    finally:
        server.server_close()

    assert rc == 0
    out = capsys.readouterr().out
    assert "ok" in out.lower()


def test_run_reload_file_uses_reload_file_mutation() -> None:
    payload = {
        "data": {
            "reloadFile": {
                "success": True,
                "message": "ok",
                "event": {
                    "outcome": "ok",
                    "summary": "done",
                    "appsStarted": [],
                    "appsTerminated": [],
                    "firstErrorLine": None,
                    "oldCodeStillRunning": False,
                    "durationMs": 50.0,
                },
            },
        },
    }
    capture = _RequestCapture()
    capture.enqueue_json(payload)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        run_reload("config.yml", base_url, "tok", "/apps/heating_apps.py", is_file=True)
    finally:
        server.server_close()

    body = json.loads(capture.requests[0]["body"])
    assert "reloadFile" in body["query"]
    assert body["variables"]["path"] == "/apps/heating_apps.py"


def test_run_reload_failure_shows_error(capsys: Any) -> None:
    payload = {
        "data": {
            "reloadApp": {
                "success": False,
                "message": "import error",
                "event": {
                    "outcome": "aborted",
                    "summary": "aborted",
                    "appsStarted": [],
                    "appsTerminated": [],
                    "firstErrorLine": "SyntaxError: invalid syntax",
                    "oldCodeStillRunning": True,
                    "durationMs": 10.0,
                },
            },
        },
    }
    capture = _RequestCapture()
    capture.enqueue_json(payload)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_reload("config.yml", base_url, "tok", "heating")
    finally:
        server.server_close()

    assert rc == 1
    err = capsys.readouterr().err
    assert "import error" in err or "SyntaxError" in err


def test_run_reload_old_code_warning(capsys: Any) -> None:
    """When old code is still running, a warning is printed."""
    old_code_resp = {
        "data": {
            "reloadApp": {
                "success": True,
                "message": "partial",
                "event": {
                    "outcome": "partial",
                    "summary": "partial reload",
                    "appsStarted": [],
                    "appsTerminated": [],
                    "firstErrorLine": None,
                    "oldCodeStillRunning": True,
                    "durationMs": 80.0,
                },
            },
        },
    }
    capture = _RequestCapture()
    capture.enqueue_json(old_code_resp)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_reload("config.yml", base_url, "tok", "heating")
    finally:
        server.server_close()

    out = capsys.readouterr().out
    assert "old code" in out.lower() or "WARNING" in out


# ---------------------------------------------------------------------------
# run_callbacks
# ---------------------------------------------------------------------------

_CALLBACKS_RESP = {
    "data": {
        "application": {
            "appName": "heating",
            "status": "RUNNING",
            "callbacks": {
                "nodes": [
                    {
                        "id": "cb-1",
                        "callbackType": "scheduler",
                        "callback": "HeatingApp.on_schedule",
                        "isRegistered": True,
                        "timesCalled": 42,
                        "lastCallDatetime": "2026-07-03T10:00:00",
                        "lastErrorDatetime": None,
                        "description": "daily(08:00)",
                    },
                ],
            },
        },
    },
}


def test_run_callbacks_success(capsys: Any) -> None:
    capture = _RequestCapture()
    capture.enqueue_json(_CALLBACKS_RESP)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_callbacks("config.yml", base_url, "tok", "heating")
    finally:
        server.server_close()

    assert rc == 0
    out = capsys.readouterr().out
    assert "heating" in out
    assert "on_schedule" in out
    assert "42" in out


def test_run_callbacks_json_output(capsys: Any) -> None:
    capture = _RequestCapture()
    capture.enqueue_json(_CALLBACKS_RESP)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_callbacks("config.yml", base_url, "tok", "heating", json_out=True)
    finally:
        server.server_close()

    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["appName"] == "heating"


def test_run_callbacks_app_not_found(capsys: Any) -> None:
    capture = _RequestCapture()
    capture.enqueue_json({"data": {"application": None}})
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_callbacks("config.yml", base_url, "tok", "missing")
    finally:
        server.server_close()

    assert rc == 1
    err = capsys.readouterr().err
    assert "not found" in err


# ---------------------------------------------------------------------------
# CLI argparse wiring (end-to-end through main())
# ---------------------------------------------------------------------------


def test_cli_status_subcommand_dispatches(tmp_path: Any) -> None:
    """``domovoy status`` reaches _handle_status via main()."""
    with patch.object(ops_module, "run_status", return_value=0) as mock_fn:
        rc = main(["status", "--url", "http://localhost:8081", "--token", "t"])
    assert rc == 0
    mock_fn.assert_called_once()
    _, kwargs = mock_fn.call_args
    # url and token passed through
    assert kwargs.get("url") == "http://localhost:8081" or mock_fn.call_args[0][1] == "http://localhost:8081"


def test_cli_logs_subcommand_dispatches(tmp_path: Any) -> None:
    with patch.object(ops_module, "run_logs", return_value=0) as mock_fn:
        rc = main(["logs", "--app", "myapp", "--level", "ERROR", "-n", "50", "--url", "http://h:8081", "--token", "t"])
    assert rc == 0
    mock_fn.assert_called_once()


def test_cli_restart_subcommand_dispatches() -> None:
    with patch.object(ops_module, "run_restart", return_value=0) as mock_fn:
        rc = main(["restart", "myapp", "--url", "http://h:8081", "--token", "t"])
    assert rc == 0
    mock_fn.assert_called_once()


def test_cli_reload_subcommand_dispatches() -> None:
    with patch.object(ops_module, "run_reload", return_value=0) as mock_fn:
        rc = main(["reload", "myapp", "--url", "http://h:8081", "--token", "t"])
    assert rc == 0
    mock_fn.assert_called_once()


def test_cli_reload_file_flag() -> None:
    with patch.object(ops_module, "run_reload", return_value=0) as mock_fn:
        rc = main(["reload", "/apps/foo_apps.py", "--file", "--url", "http://h:8081", "--token", "t"])
    assert rc == 0
    call_args = mock_fn.call_args
    # is_file should be True
    is_file = call_args[1].get("is_file") or (len(call_args[0]) > 4 and call_args[0][4])
    assert is_file is True


def test_cli_callbacks_subcommand_dispatches() -> None:
    with patch.object(ops_module, "run_callbacks", return_value=0) as mock_fn:
        rc = main(["callbacks", "myapp", "--url", "http://h:8081", "--token", "t"])
    assert rc == 0
    mock_fn.assert_called_once()


def test_cli_logs_follow_flag() -> None:
    with patch.object(ops_module, "run_logs", return_value=0) as mock_fn:
        rc = main(["logs", "--follow", "--url", "http://h:8081", "--token", "t"])
    assert rc == 0
    call_args = mock_fn.call_args
    follow = call_args[1].get("follow") or False
    assert follow is True


def test_cli_status_json_flag() -> None:
    with patch.object(ops_module, "run_status", return_value=0) as mock_fn:
        rc = main(["status", "--json", "--url", "http://h:8081", "--token", "t"])
    assert rc == 0
    call_args = mock_fn.call_args
    json_out = call_args[1].get("json_out") or False
    assert json_out is True


# ---------------------------------------------------------------------------
# webhook fire command
# ---------------------------------------------------------------------------


def test_webhook_fire_json_body() -> None:
    """Test webhook fire with JSON body."""
    capture = _RequestCapture()
    capture.enqueue(200, {"Content-Type": "application/json"}, json.dumps({"ok": True}))
    server, base_url = _start_server(capture, num_requests=1)

    from domovoy.cli_ops import run_webhook_fire  # noqa: PLC0415

    try:
        rc = run_webhook_fire(
            "config.yml",
            base_url,
            None,
            "myapp/test",
            method="POST",
            body=b'{"key": "value"}',
        )
    finally:
        server.server_close()

    assert rc == 0
    assert len(capture.requests) == 1
    req = capture.requests[0]
    assert req["method"] == "POST"
    assert "/apps/myapp/test" in req["path"]
    assert req["body"] == b'{"key": "value"}'


def test_webhook_fire_get_with_query_params() -> None:
    """Test webhook fire with GET method and query parameters."""
    capture = _RequestCapture()
    capture.enqueue(204, {}, b"")
    server, base_url = _start_server(capture, num_requests=1)

    from domovoy.cli_ops import run_webhook_fire  # noqa: PLC0415

    try:
        rc = run_webhook_fire(
            "config.yml",
            base_url,
            None,
            "cam_app/motion",
            method="GET",
            query=["zone=driveway", "source=camera1"],
        )
    finally:
        server.server_close()

    assert rc == 0
    assert len(capture.requests) == 1
    req = capture.requests[0]
    assert req["method"] == "GET"
    assert "zone=driveway" in req["path"]
    assert "source=camera1" in req["path"]


def test_webhook_fire_with_headers() -> None:
    """Test webhook fire with custom headers."""
    capture = _RequestCapture()
    capture.enqueue(200, {"Content-Type": "application/json"}, b'{"status": "ok"}')
    server, base_url = _start_server(capture, num_requests=1)

    from domovoy.cli_ops import run_webhook_fire  # noqa: PLC0415

    try:
        rc = run_webhook_fire(
            "config.yml",
            base_url,
            None,
            "webhook_app/test",
            headers=["X-Custom: value1", "X-Another: value2"],
        )
    finally:
        server.server_close()

    assert rc == 0
    assert len(capture.requests) == 1
    req = capture.requests[0]
    assert req["headers"].get("X-Custom") == "value1"
    assert req["headers"].get("X-Another") == "value2"


def test_webhook_fire_with_auth_token() -> None:
    """Test webhook fire sends bearer token."""
    capture = _RequestCapture()
    capture.enqueue(204, {}, b"")
    server, base_url = _start_server(capture, num_requests=1)

    from domovoy.cli_ops import run_webhook_fire  # noqa: PLC0415

    try:
        rc = run_webhook_fire(
            "config.yml",
            base_url,
            "my-token",
            "app/path",
        )
    finally:
        server.server_close()

    assert rc == 0
    assert len(capture.requests) == 1
    req = capture.requests[0]
    assert req["headers"].get("Authorization") == "Bearer my-token"


def test_webhook_fire_hmac_sha256_signature() -> None:
    """Test webhook fire with HMAC-SHA256 signature."""
    capture = _RequestCapture()
    capture.enqueue(200, {"Content-Type": "application/json"}, b'{"signed": true}')
    server, base_url = _start_server(capture, num_requests=1)

    from domovoy.cli_ops import run_webhook_fire  # noqa: PLC0415

    body = b'{"test": "payload"}'
    secret = "my-secret"

    try:
        rc = run_webhook_fire(
            "config.yml",
            base_url,
            None,
            "github_app/webhook",
            body=body,
            sign_hmac=True,
            sign_hmac_secret=secret,
            sign_hmac_header="X-Hub-Signature-256",
            sign_hmac_prefix="sha256=",
        )
    finally:
        server.server_close()

    assert rc == 0
    assert len(capture.requests) == 1
    req = capture.requests[0]

    # Verify HMAC signature was computed correctly
    import hmac as hmac_module
    import hashlib

    expected_sig = hmac_module.new(secret.encode(), body, hashlib.sha256).hexdigest()
    received_sig = req["headers"].get("X-Hub-Signature-256", "")
    assert received_sig == f"sha256={expected_sig}"


def test_webhook_fire_invalid_webhook_spec() -> None:
    """Test webhook fire with invalid webhook spec (missing /)."""
    from domovoy.cli_ops import run_webhook_fire  # noqa: PLC0415

    rc = run_webhook_fire(
        "config.yml",
        "http://localhost:8081",
        None,
        "invalid-spec-no-slash",
    )
    assert rc == 2


def test_webhook_fire_connection_error() -> None:
    """Test webhook fire when server is down."""
    from domovoy.cli_ops import run_webhook_fire  # noqa: PLC0415

    rc = run_webhook_fire(
        "config.yml",
        "http://127.0.0.1:19999",
        None,
        "app/path",
    )
    assert rc == 2


def test_webhook_fire_non_2xx_status() -> None:
    """Test webhook fire returns 1 on non-2xx response."""
    capture = _RequestCapture()
    capture.enqueue(404, {"Content-Type": "application/json"}, b'{"error": "not found"}')
    server, base_url = _start_server(capture, num_requests=1)

    from domovoy.cli_ops import run_webhook_fire  # noqa: PLC0415

    try:
        rc = run_webhook_fire(
            "config.yml",
            base_url,
            None,
            "app/missing",
        )
    finally:
        server.server_close()

    assert rc == 1


def test_webhook_fire_cli_dispatch() -> None:
    """Test webhook fire subcommand dispatches from main()."""
    with patch.object(ops_module, "run_webhook_fire", return_value=0) as mock_fn:
        rc = main(["webhook", "fire", "myapp/test", "--url", "http://h:8081", "--token", "t"])
    assert rc == 0
    mock_fn.assert_called_once()


def test_webhook_fire_cli_with_body_file(tmp_path: Any) -> None:
    """Test webhook fire with --body-file."""
    body_file = tmp_path / "body.json"
    body_file.write_text('{"test": "data"}')

    with patch.object(ops_module, "run_webhook_fire", return_value=0) as mock_fn:
        rc = main(
            [
                "webhook",
                "fire",
                "myapp/test",
                "--body-file",
                str(body_file),
                "--url",
                "http://h:8081",
                "--token",
                "t",
            ]
        )
    assert rc == 0
    # Verify body was read from file
    call_args = mock_fn.call_args
    body_arg = call_args[1].get("body")
    assert body_arg == b'{"test": "data"}'


def test_webhook_fire_cli_body_file_not_found() -> None:
    """Test webhook fire with --body-file when file does not exist."""
    rc = main(
        [
            "webhook",
            "fire",
            "myapp/test",
            "--body-file",
            "/nonexistent/file.json",
            "--url",
            "http://h:8081",
        ]
    )
    assert rc == 2


def test_webhook_fire_cli_with_headers() -> None:
    """Test webhook fire --header argument."""
    with patch.object(ops_module, "run_webhook_fire", return_value=0) as mock_fn:
        rc = main(
            [
                "webhook",
                "fire",
                "myapp/test",
                "--header",
                "X-Custom:value1",
                "--header",
                "X-Another:value2",
                "--url",
                "http://h:8081",
            ]
        )
    assert rc == 0
    call_args = mock_fn.call_args
    headers = call_args[1].get("headers")
    assert headers == ["X-Custom:value1", "X-Another:value2"]


def test_webhook_fire_cli_with_query() -> None:
    """Test webhook fire --query argument."""
    with patch.object(ops_module, "run_webhook_fire", return_value=0) as mock_fn:
        rc = main(
            [
                "webhook",
                "fire",
                "cam_app/motion",
                "--query",
                "zone=driveway",
                "--query",
                "source=cam1",
                "--url",
                "http://h:8081",
            ]
        )
    assert rc == 0
    call_args = mock_fn.call_args
    query_params = call_args[1].get("query")
    assert query_params == ["zone=driveway", "source=cam1"]


# ---------------------------------------------------------------------------
# explain command
# ---------------------------------------------------------------------------

_EXPLAIN_RESP = {
    "data": {
        "application": {
            "appName": "heating",
            "className": "HeatingApp",
            "status": "RUNNING",
            "callbacks": {
                "nodes": [
                    {
                        "id": "cb-1",
                        "callbackType": "scheduler",
                        "callback": "HeatingApp.on_schedule",
                        "isRegistered": True,
                        "timesCalled": 5,
                        "lastCallDatetime": "2026-07-03T08:00:00",
                        "lastErrorDatetime": None,
                        "description": None,
                        "trigger": "cron[hour='8', minute='0']",
                        "job": {"nextRunAt": "2026-07-04T08:00:00+00:00"},
                    },
                    {
                        "id": "cb-2",
                        "callbackType": "event",
                        "callback": "HeatingApp.on_temp_change",
                        "isRegistered": True,
                        "timesCalled": 12,
                        "lastCallDatetime": "2026-07-03T15:30:00",
                        "lastErrorDatetime": "2026-07-02T09:00:00",
                        "description": "to='on', for_=300s",
                        "events": ["sensor.temperature"],
                    },
                    {
                        "id": "cb-3",
                        "callbackType": "webhook",
                        "callback": "HeatingApp.on_webhook",
                        "isRegistered": True,
                        "timesCalled": 0,
                        "lastCallDatetime": None,
                        "lastErrorDatetime": None,
                        "description": None,
                        "webhookPath": "sync",
                    },
                ],
            },
            "serventEntities": {
                "nodes": [
                    {
                        "serventId": "temp_sensor",
                        "entityType": "sensor",
                        "name": "Temperature",
                        "entityId": "sensor.heating_temperature",
                    },
                ],
            },
        },
    },
}


def test_run_explain_success(capsys: Any) -> None:
    """Explain renders schedules (with next fire), listeners, webhooks, and entities."""
    capture = _RequestCapture()
    capture.enqueue_json(_EXPLAIN_RESP)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_explain("config.yml", base_url, "tok", "heating")
    finally:
        server.server_close()

    assert rc == 0
    out = capsys.readouterr().out
    assert "App: heating (HeatingApp, status=RUNNING)" in out
    # Scheduler: trigger label + next fire time
    assert "cron[hour='8', minute='0']" in out
    assert "next 2026-07-04T08:00:00" in out
    # State listener: entity id label + filter description
    assert "sensor.temperature" in out
    assert "filter: to='on', for_=300s" in out
    # Webhook path
    assert "webhook(sync)" in out
    # Servent entity inventory
    assert "[sensor] Temperature (sensor.heating_temperature)" in out
    # Call stats and last error surfaced
    assert "times_called=12" in out
    assert "last_error=2026-07-02T09:00:00" in out


def test_run_explain_json_output(capsys: Any) -> None:
    capture = _RequestCapture()
    capture.enqueue_json(_EXPLAIN_RESP)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_explain("config.yml", base_url, "tok", "heating", json_out=True)
    finally:
        server.server_close()

    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["appName"] == "heating"
    assert data["className"] == "HeatingApp"
    assert len(data["callbacks"]["nodes"]) == 3
    assert data["serventEntities"]["nodes"][0]["entityId"] == "sensor.heating_temperature"


def test_run_explain_app_not_found(capsys: Any) -> None:
    capture = _RequestCapture()
    capture.enqueue_json({"data": {"application": None}})
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_explain("config.yml", base_url, "tok", "missing")
    finally:
        server.server_close()

    assert rc == 1
    assert "not found" in capsys.readouterr().err


def test_run_explain_no_registrations(capsys: Any) -> None:
    """An app with no callbacks/entities renders the 'nothing' line, exit 0."""
    resp = {
        "data": {
            "application": {
                "appName": "empty_app",
                "className": "EmptyApp",
                "status": "RUNNING",
                "callbacks": {"nodes": []},
                "serventEntities": {"nodes": []},
            },
        },
    }
    capture = _RequestCapture()
    capture.enqueue_json(resp)
    server, base_url = _start_server(capture, num_requests=1)

    try:
        rc = run_explain("config.yml", base_url, "tok", "empty_app")
    finally:
        server.server_close()

    assert rc == 0
    out = capsys.readouterr().out
    assert "App: empty_app (EmptyApp, status=RUNNING)" in out
    assert "Registered: nothing" in out


def test_cli_explain_subcommand_dispatches() -> None:
    """``domovoy explain`` reaches run_explain via main()."""
    with patch.object(ops_module, "run_explain", return_value=0) as mock_fn:
        rc = main(["explain", "myapp", "--url", "http://h:8081", "--token", "t"])
    assert rc == 0
    mock_fn.assert_called_once()
    args, kwargs = mock_fn.call_args
    assert args[3] == "myapp"
    assert kwargs.get("json_out") is False


async def test_explain_gql_query_is_valid_against_real_schema() -> None:
    """_EXPLAIN_GQL executes against the real strawberry schema (no drift).

    Guards the inline fragments (SchedulerCallback/EventCallback/WebhookCallback)
    and the serventEntities field name.
    """
    from domovoy.core.app_infra import (  # noqa: PLC0415
        AppStatus,
        AppWrapper,
        EventCallbackRegistration,
    )
    from domovoy.core.services.webapi.schema import build_schema  # noqa: PLC0415

    wrapper = AppWrapper(
        config=MagicMock(),
        app_name="alpha",
        filepath="/apps/alpha.py",
        module_name="alpha_apps",
        class_name="AlphaApp",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs="AlphaApp.alpha",
    )
    wrapper.event_callbacks["event-1"] = EventCallbackRegistration(
        id="event-1",
        callback=lambda: None,
        is_registered=True,
        events=["sensor.temperature"],
        description="to='on'",
    )

    async def get_apps() -> dict[str, AppWrapper]:
        return {"alpha": wrapper}

    schema = build_schema(
        get_all_apps_by_name=get_apps,
        get_log_entries=lambda **_: [],
        request_shutdown=None,
    )

    result = await schema.execute(ops_module._EXPLAIN_GQL, variable_values={"appName": "alpha"})  # noqa: SLF001
    assert result.errors is None, result.errors
    assert result.data is not None
    app = result.data["application"]
    assert app["className"] == "AlphaApp"
    node = app["callbacks"]["nodes"][0]
    assert node["events"] == ["sensor.temperature"]
    assert node["description"] == "to='on'"
    assert app["serventEntities"]["nodes"] == []
