"""Thin HTTP client for ``domovoy status / logs / restart / reload``.

All subcommands talk to the running instance's web API (GraphQL for most
operations, SSE for ``--follow``).  Connection settings are resolved from
``config.yml`` (same discovery pattern as ``cli_secrets.py``) with
``--url`` / ``--token`` overrides.  No new server-side surface is added —
every call uses existing endpoints.

GraphQL queries used:
  - ``applications { appName, className, status, callbacks { nodes { id } },
      logs(limit:1) { nodes { lastErrorDatetime? } } }``
    → ``status`` table
  - ``logs(appName:, level:, limit:)``
    → ``logs`` (ring-buffer snapshot)
  - ``mutation restartApp(appName:)``
    → ``restart``
  - ``mutation reloadApp(appName:) / reloadFile(path:)``
    → ``reload``

Follow mode (``logs --follow``) connects to ``GET /logs/stream`` (log-streaming SSE)
using the ``?token=`` query-param auth mode so the stdlib ``http.client``
can stream it without custom headers.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any  # noqa: UP035

# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------


class OpsClientError(Exception):
    """Raised for clean, user-visible errors (no traceback shown)."""


def _resolve_connection(
    config_path: str,
    url_override: str | None,
    token_override: str | None,
) -> tuple[str, str | None]:
    """Return ``(base_url, auth_token)`` for the running instance.

    Priority: CLI overrides > config.yml > built-in defaults.
    ``base_url`` is like ``http://127.0.0.1:8081`` (no trailing slash).
    ``auth_token`` may be ``None`` when auth is disabled.
    """
    # Load config only if we actually need it (no override for both)
    cfg_url: str | None = None
    cfg_token: str | None = None

    if url_override is None or token_override is None:
        try:
            cfg_url, cfg_token = _load_connection_from_config(config_path)
        except Exception:  # noqa: BLE001
            # Config absent / unreadable — fall back to defaults
            pass

    address = "127.0.0.1"
    port = 8081
    if cfg_url:
        address_part, _, port_part = cfg_url.rpartition(":")
        if port_part.isdigit():
            address = address_part or address
            port = int(port_part)

    base_url = url_override or f"http://{address}:{port}"
    # Strip trailing slash for consistency
    base_url = base_url.rstrip("/")

    token = token_override if token_override is not None else cfg_token
    return base_url, token


def _load_connection_from_config(config_path: str) -> tuple[str | None, str | None]:
    """Parse config.yml just enough to extract webapi address/port/auth_token.

    Returns ``(url_or_none, token_or_none)`` where url is ``"host:port"``.
    Intentionally lightweight — we do NOT run the full config loader here so
    that offline / partial configs still work.
    """
    import yaml  # noqa: PLC0415 — optional import, yaml always present (pyserde dep)

    raw = Path(config_path).read_text()
    data = yaml.safe_load(raw) or {}
    webapi = data.get("webapi") or {}
    address = webapi.get("address") or "127.0.0.1"
    port = webapi.get("port") or 8081
    raw_token = webapi.get("auth_token")

    # Resolve SecretRef-style token from vault when possible; fall back to
    # raw string (covers the plain-string case without vault machinery).
    token = _maybe_resolve_secret_token(raw_token, config_path, data)

    url = f"{address}:{port}"
    return url, token


def _maybe_resolve_secret_token(raw_token: Any, config_path: str, data: dict[str, Any]) -> str | None:
    """Attempt to resolve a SecretRef-style token value.

    If raw_token is a plain string, return it as-is.
    If it is a dict with a ``secret`` key, try vault resolution.
    Returns ``None`` when unresolvable (vault not configured, key missing, etc.).
    """
    if raw_token is None:
        return None
    if isinstance(raw_token, str):
        return raw_token
    if not isinstance(raw_token, dict) or "secret" not in raw_token:
        # Unrecognised shape — ignore safely
        return None

    secret_key: str = raw_token["secret"]
    secrets_cfg = data.get("secrets") or {}
    secrets_file = secrets_cfg.get("file")
    vault_password_file = secrets_cfg.get("vault_password_file")

    if not secrets_file:
        return None

    try:
        # Resolve relative paths the same way the main config loader would
        config_dir = str(Path(config_path).parent)
        secrets_path = Path(secrets_file) if Path(secrets_file).is_absolute() else Path(config_dir) / secrets_file

        from domovoy.core.services.secrets.vault import SecretsVault  # noqa: PLC0415

        pass_file = None
        if vault_password_file:
            pp = (
                Path(vault_password_file)
                if Path(vault_password_file).is_absolute()
                else Path(config_dir) / vault_password_file
            )
            pass_file = str(pp) if pp.exists() else None

        vault = SecretsVault(str(secrets_path), password_file=pass_file)
        return vault.get(secret_key)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Raw HTTP helpers — stdlib only, no aiohttp
# ---------------------------------------------------------------------------


def _graphql_request(
    base_url: str,
    token: str | None,
    query: str,
    variables: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """POST a GraphQL query and return the ``data`` dict.

    Raises :exc:`OpsClientError` with a human-readable message on any failure.
    """
    url = f"{base_url}/graphql"
    payload: dict[str, Any] = {"query": query}
    if variables:
        payload["variables"] = variables

    body = json.dumps(payload).encode()
    headers: dict[str, str] = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            raw = resp.read()
            result: dict[str, Any] = json.loads(raw)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            msg = "Authentication failed: invalid or missing auth token (try --token)"
        elif exc.code == 403:
            msg = "Authentication failed: token not accepted (try --token)"
        else:
            body_snippet = ""
            try:
                body_snippet = f": {exc.read()[:200]!r}"
            except Exception:  # noqa: BLE001
                pass
            msg = f"HTTP {exc.code} from {url}{body_snippet}"
        raise OpsClientError(msg) from exc
    except urllib.error.URLError as exc:
        raise OpsClientError(f"Cannot connect to Domovoy at {base_url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise OpsClientError(f"Request to {url} timed out") from exc
    except json.JSONDecodeError as exc:
        raise OpsClientError(f"Non-JSON response from {url}: {exc}") from exc

    if "errors" in result:
        errs = result["errors"]
        msg_text = "; ".join(e.get("message", str(e)) for e in errs)
        raise OpsClientError(f"GraphQL error: {msg_text}")

    return result.get("data", {})


def _healthz_request(
    base_url: str,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """GET /healthz (unauthenticated) and return the JSON body."""
    url = f"{base_url}/healthz"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return json.loads(resp.read())
    except urllib.error.URLError as exc:
        raise OpsClientError(f"Cannot connect to Domovoy at {base_url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise OpsClientError(f"GET /healthz timed out at {base_url}") from exc
    except json.JSONDecodeError as exc:
        raise OpsClientError(f"Non-JSON /healthz response: {exc}") from exc


# ---------------------------------------------------------------------------
# status command
# ---------------------------------------------------------------------------

_STATUS_GQL = """
query DomovoyStatus {
  applications {
    appName
    className
    status
    callbacks {
      count
    }
    logs(level: ERROR, limit: 1) {
      nodes {
        timestamp
        message
      }
    }
  }
}
"""


def run_status(
    config: str,
    url: str | None,
    token: str | None,
    *,
    json_out: bool = False,
) -> int:
    """Implement ``domovoy status``.

    Exit 0 when all apps are healthy, 1 when any app is FAILED, 2 on error.
    """
    try:
        base_url, resolved_token = _resolve_connection(config, url, token)
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    # Try /healthz first (fast, unauthenticated) for engine-level info
    engine_info: dict[str, Any] = {}
    try:
        engine_info = _healthz_request(base_url)
    except OpsClientError:
        pass  # Engine info is optional — continue without it

    try:
        data = _graphql_request(base_url, resolved_token, _STATUS_GQL)
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    apps: list[dict[str, Any]] = data.get("applications", [])

    if json_out:
        output = {"engine": engine_info, "apps": apps}
        print(json.dumps(output, default=str, indent=2))
        any_failed = any(a.get("status") == "FAILED" for a in apps)
        return 1 if any_failed else 0

    # Human-readable table
    if engine_info:
        status_label = engine_info.get("status", "?")
        uptime = engine_info.get("uptime_s")
        version = engine_info.get("version", "?")
        uptime_str = f"{uptime:.0f}s" if uptime is not None else "?"
        print(f"Engine: {status_label}  uptime={uptime_str}  version={version}  url={base_url}")
    else:
        print(f"Engine: ? (could not reach /healthz)  url={base_url}")

    if not apps:
        print("No apps registered.")
        return 0

    # Column widths
    col_name = max(len("APP"), *(len(a.get("appName", "")) for a in apps))
    col_class = max(len("CLASS"), *(len(a.get("className", "")) for a in apps))
    col_status = max(len("STATUS"), *(len(a.get("status", "")) for a in apps))
    col_cbs = len("CALLBACKS")

    header = (
        f"{'APP':<{col_name}}  {'CLASS':<{col_class}}  {'STATUS':<{col_status}}  {'CALLBACKS':>{col_cbs}}  LAST_ERROR"
    )
    print()
    print(header)
    print("-" * len(header))

    any_failed = False
    for app in apps:
        name = app.get("appName", "")
        cls = app.get("className", "")
        status = app.get("status", "")
        cb_count = app.get("callbacks", {}).get("count", 0)
        logs_nodes = app.get("logs", {}).get("nodes", [])
        last_err = ""
        if logs_nodes:
            first = logs_nodes[0]
            ts = first.get("timestamp", "")[:19]  # trim microseconds
            msg = first.get("message", "")[:60]
            last_err = f"{ts} {msg}"

        if status == "FAILED":
            any_failed = True
            status_display = f"*{status}"
        else:
            status_display = status

        row = (
            f"{name:<{col_name}}  {cls:<{col_class}}  {status_display:<{col_status}}  {cb_count:>{col_cbs}}  {last_err}"
        )
        print(row)

    if any_failed:
        print("\n* FAILED apps detected — exit code 1")

    return 1 if any_failed else 0


# ---------------------------------------------------------------------------
# logs command
# ---------------------------------------------------------------------------

_LOGS_GQL = """
query DomovoyLogs($appName: String, $level: LogLevel, $limit: Int!, $contains: String) {
  logs(appName: $appName, level: $level, limit: $limit) {
    nodes {
      timestamp
      level
      appName
      message
    }
    count
  }
}
"""

_LEVEL_VALUES = ("TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def run_logs(
    config: str,
    url: str | None,
    token: str | None,
    *,
    app: str | None = None,
    level: str | None = None,
    limit: int = 200,
    follow: bool = False,
    contains: str | None = None,
    json_out: bool = False,
) -> int:
    """Implement ``domovoy logs``."""
    if level is not None and level.upper() not in _LEVEL_VALUES:
        print(f"Error: --level must be one of {', '.join(_LEVEL_VALUES)}", file=sys.stderr)
        return 2

    try:
        base_url, resolved_token = _resolve_connection(config, url, token)
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if follow:
        return _logs_follow(base_url, resolved_token, app=app, level=level, contains=contains)

    # Snapshot via GraphQL
    variables: dict[str, Any] = {"limit": limit}
    if app:
        variables["appName"] = app
    if level:
        variables["level"] = level.upper()

    try:
        data = _graphql_request(base_url, resolved_token, _LOGS_GQL, variables)
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    nodes: list[dict[str, Any]] = data.get("logs", {}).get("nodes", [])

    # Apply contains filter client-side (GraphQL schema does not expose it)
    if contains:
        cl = contains.lower()
        nodes = [n for n in nodes if cl in n.get("message", "").lower()]

    if json_out:
        print(json.dumps(nodes, default=str, indent=2))
        return 0

    if not nodes:
        print("No log entries found.")
        return 0

    # Newest-first from GraphQL; print oldest-first for readability
    for entry in reversed(nodes):
        ts = entry.get("timestamp", "")[:23]  # keep up to milliseconds
        lvl = entry.get("level", "?")
        app_n = entry.get("appName") or ""
        msg = entry.get("message", "")
        if app_n:
            print(f"{ts}  {lvl:<8}  [{app_n}]  {msg}")
        else:
            print(f"{ts}  {lvl:<8}  {msg}")

    return 0


def _logs_follow(
    base_url: str,
    token: str | None,
    *,
    app: str | None,
    level: str | None,
    contains: str | None,
) -> int:
    """Stream ``GET /logs/stream`` (log-streaming SSE) until Ctrl-C."""
    import http.client  # noqa: PLC0415
    import urllib.parse  # noqa: PLC0415

    parsed = urllib.parse.urlparse(base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8081
    use_https = parsed.scheme == "https"

    params: dict[str, str] = {}
    if token:
        params["token"] = token
    if app:
        params["app_name"] = app
    if level:
        params["level"] = level.upper()
    if contains:
        params["contains"] = contains

    path = "/logs/stream"
    if params:
        path = f"{path}?{urllib.parse.urlencode(params)}"

    try:
        if use_https:
            import ssl  # noqa: PLC0415

            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host,
                port,
                context=ssl.create_default_context(),
            )
        else:
            conn = http.client.HTTPConnection(host, port)

        conn.request("GET", path)
        resp = conn.getresponse()
    except ConnectionRefusedError:
        print(f"Error: Cannot connect to Domovoy at {base_url}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if resp.status == 401:
        print("Error: Authentication failed: invalid or missing auth token (try --token)", file=sys.stderr)
        return 2
    if resp.status == 403:
        print("Error: Authentication failed: token not accepted (try --token)", file=sys.stderr)
        return 2
    if resp.status == 404:
        print(
            "Error: /logs/stream returned 404 — is webapi.log_stream.enabled: true in config.yml?",
            file=sys.stderr,
        )
        return 2
    if resp.status != 200:
        print(f"Error: /logs/stream returned HTTP {resp.status}", file=sys.stderr)
        return 2

    print(f"Following log stream from {base_url}/logs/stream  (Ctrl-C to stop)")

    buf = b""
    try:
        while True:
            chunk = resp.read(1)
            if not chunk:
                print("Stream closed by server.")
                break
            buf += chunk
            # SSE events are terminated by a blank line (\n\n or \r\n\r\n)
            if b"\n\n" in buf or b"\r\n\r\n" in buf:
                raw = buf.decode("utf-8", errors="replace")
                buf = b""
                _process_sse_event(raw)
    except KeyboardInterrupt:
        pass
    finally:
        conn.close()

    return 0


def _process_sse_event(raw: str) -> None:
    """Parse and print one SSE event block."""
    event_type = "message"
    data_lines: list[str] = []
    for line in raw.splitlines():
        if line.startswith("event:"):
            event_type = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].strip())
        # Skip id/retry/comment lines

    if event_type == "dropped":
        print("[stream] some log entries were dropped (slow client or burst)")
        return
    if not data_lines:
        return  # keepalive comment or empty event

    payload_str = "\n".join(data_lines)
    try:
        entry = json.loads(payload_str)
    except json.JSONDecodeError:
        return

    ts = entry.get("timestamp", "")[:23]
    lvl = entry.get("level", "?")
    app_n = entry.get("app_name") or entry.get("appName") or ""
    msg = entry.get("message", "")
    if app_n:
        print(f"{ts}  {lvl:<8}  [{app_n}]  {msg}")
    else:
        print(f"{ts}  {lvl:<8}  {msg}")


# ---------------------------------------------------------------------------
# restart command
# ---------------------------------------------------------------------------

_RESTART_GQL = """
mutation DomovoyRestart($appName: String!) {
  restartApp(appName: $appName) {
    success
    message
    appName
    status
  }
}
"""


def run_restart(
    config: str,
    url: str | None,
    token: str | None,
    app_name: str,
) -> int:
    """Implement ``domovoy restart <app>``."""
    try:
        base_url, resolved_token = _resolve_connection(config, url, token)
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    try:
        data = _graphql_request(base_url, resolved_token, _RESTART_GQL, {"appName": app_name})
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    result = data.get("restartApp", {})
    success = result.get("success", False)
    message = result.get("message", "")
    status = result.get("status", "?")

    if success:
        print(f"Restarted {app_name}: {message}  (status={status})")
        return 0
    print(f"Restart failed for {app_name}: {message}  (status={status})", file=sys.stderr)
    return 1


# ---------------------------------------------------------------------------
# reload command
# ---------------------------------------------------------------------------

_RELOAD_APP_GQL = """
mutation DomovoyReloadApp($appName: String!) {
  reloadApp(appName: $appName) {
    success
    message
    event {
      outcome
      summary
      appsStarted
      appsTerminated
      firstErrorLine
      oldCodeStillRunning
      durationMs
    }
  }
}
"""

_RELOAD_FILE_GQL = """
mutation DomovoyReloadFile($path: String!) {
  reloadFile(path: $path) {
    success
    message
    event {
      outcome
      summary
      appsStarted
      appsTerminated
      firstErrorLine
      oldCodeStillRunning
      durationMs
    }
  }
}
"""


def run_reload(
    config: str,
    url: str | None,
    token: str | None,
    target: str,
    *,
    is_file: bool = False,
) -> int:
    """Implement ``domovoy reload <target>``."""
    try:
        base_url, resolved_token = _resolve_connection(config, url, token)
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if is_file:
        gql = _RELOAD_FILE_GQL
        variables: dict[str, str] = {"path": target}
        key = "reloadFile"
    else:
        gql = _RELOAD_APP_GQL
        variables = {"appName": target}
        key = "reloadApp"

    try:
        data = _graphql_request(base_url, resolved_token, gql, variables)
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    result = data.get(key, {})
    success = result.get("success", False)
    message = result.get("message", "")
    event = result.get("event") or {}

    if not success:
        print(f"Reload failed: {message}", file=sys.stderr)
        if event.get("firstErrorLine"):
            print(f"  First error: {event['firstErrorLine']}", file=sys.stderr)
        return 1

    outcome = event.get("outcome", "?")
    summary = event.get("summary") or message
    duration = event.get("durationMs")
    old_code = event.get("oldCodeStillRunning", False)

    print(f"Reload {outcome}: {summary}")
    if duration is not None:
        print(f"  Duration: {duration:.0f}ms")
    if old_code:
        print("  WARNING: old code is still running (reload failed for some modules)")
    if event.get("firstErrorLine"):
        print(f"  Error: {event['firstErrorLine']}")

    return 0 if success else 1


# ---------------------------------------------------------------------------
# callbacks command
# ---------------------------------------------------------------------------

_CALLBACKS_GQL = """
query DomovoyCallbacks($appName: String!) {
  application(appName: $appName) {
    appName
    status
    callbacks {
      nodes {
        id
        callbackType
        callback
        isRegistered
        timesCalled
        lastCallDatetime
        lastErrorDatetime
        description
      }
    }
  }
}
"""


def run_callbacks(
    config: str,
    url: str | None,
    token: str | None,
    app_name: str,
    *,
    json_out: bool = False,
) -> int:
    """Implement ``domovoy callbacks <app>``."""
    try:
        base_url, resolved_token = _resolve_connection(config, url, token)
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    try:
        data = _graphql_request(base_url, resolved_token, _CALLBACKS_GQL, {"appName": app_name})
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    app_data = data.get("application")
    if app_data is None:
        print(f"Error: app '{app_name}' not found", file=sys.stderr)
        return 1

    if json_out:
        print(json.dumps(app_data, default=str, indent=2))
        return 0

    nodes: list[dict[str, Any]] = app_data.get("callbacks", {}).get("nodes", [])
    if not nodes:
        print(f"No callbacks for {app_name}.")
        return 0

    print(f"Callbacks for {app_name} (status={app_data.get('status', '?')}): {len(nodes)}")
    print()

    for cb in nodes:
        cb_type = cb.get("callbackType", "?")
        cb_fn = cb.get("callback", "?")
        times = cb.get("timesCalled", 0)
        last_call = (cb.get("lastCallDatetime") or "never")[:19]
        last_err = (cb.get("lastErrorDatetime") or "none")[:19]
        registered = cb.get("isRegistered", True)
        desc = cb.get("description") or ""

        print(f"  [{cb_type}] {cb_fn}")
        if desc:
            print(f"    filter: {desc}")
        print(f"    times_called={times}  last_call={last_call}  last_error={last_err}", end="")
        if not registered:
            print("  (UNREGISTERED)", end="")
        print()

    return 0


# ---------------------------------------------------------------------------
# explain command
# ---------------------------------------------------------------------------

_EXPLAIN_GQL = """
query DomovoyExplain($appName: String!) {
  application(appName: $appName) {
    appName
    className
    status
    callbacks {
      nodes {
        id
        callbackType
        callback
        isRegistered
        timesCalled
        lastCallDatetime
        lastErrorDatetime
        description
        ... on SchedulerCallback {
          trigger
          job {
            nextRunAt
          }
        }
        ... on EventCallback {
          events
        }
        ... on WebhookCallback {
          webhookPath
        }
        ... on MqttCallback {
          topicFilter
          qos
        }
      }
    }
    serventEntities {
      nodes {
        serventId
        entityType
        name
        entityId
      }
    }
  }
}
"""


def _explain_callback_label(cb: dict[str, Any]) -> str:
    """Return the bracketed label for one callback line.

    Scheduler callbacks show the trigger; event callbacks show the listened
    events (entity ids for state listeners); webhooks show the path.
    """
    cb_type = cb.get("callbackType", "?")
    if cb_type == "scheduler":
        return str(cb.get("trigger") or "scheduler")
    if cb_type == "event":
        events = cb.get("events") or []
        return ", ".join(events) if events else "event"
    if cb_type == "webhook":
        return f"webhook({cb.get('webhookPath', '?')})"
    if cb_type == "mqtt":
        return f"mqtt({cb.get('topicFilter', '?')})"
    return str(cb_type)


def run_explain(
    config: str,
    url: str | None,
    token: str | None,
    app_name: str,
    *,
    json_out: bool = False,
) -> int:
    """Implement ``domovoy explain <app>``.

    Shows what the app registered after initialize(): listeners (entities +
    filters), schedules (with next fire time), webhooks, and servent entities,
    plus per-callback call counts and last-error timestamps.
    """
    try:
        base_url, resolved_token = _resolve_connection(config, url, token)
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    try:
        data = _graphql_request(base_url, resolved_token, _EXPLAIN_GQL, {"appName": app_name})
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    app_data = data.get("application")
    if app_data is None:
        print(f"Error: app '{app_name}' not found", file=sys.stderr)
        return 1

    if json_out:
        print(json.dumps(app_data, default=str, indent=2))
        return 0

    print(f"App: {app_name} ({app_data.get('className', '?')}, status={app_data.get('status', '?')})")

    nodes: list[dict[str, Any]] = (app_data.get("callbacks") or {}).get("nodes", [])
    if not nodes:
        print("Registered: nothing (no callbacks)")
    else:
        print(f"Registered: {len(nodes)} callback(s)")
        # Stable presentation order: schedules, then listeners, then webhooks.
        order = {"scheduler": 0, "event": 1, "webhook": 2, "mqtt": 3}
        for cb in sorted(nodes, key=lambda c: order.get(c.get("callbackType", ""), 4)):
            label = _explain_callback_label(cb)
            cb_fn = cb.get("callback", "?")
            line = f"  [{label}] {cb_fn}"

            job = cb.get("job")
            if job and job.get("nextRunAt"):
                line += f" -> next {str(job['nextRunAt'])[:19]}"
            print(line)

            if cb.get("description"):
                print(f"    filter: {cb['description']}")

            times = cb.get("timesCalled", 0)
            last_call = (cb.get("lastCallDatetime") or "never")[:19]
            last_err = (cb.get("lastErrorDatetime") or "none")[:19]
            detail = f"    times_called={times}  last_call={last_call}  last_error={last_err}"
            if not cb.get("isRegistered", True):
                detail += "  (UNREGISTERED)"
            print(detail)

    servents: list[dict[str, Any]] = (app_data.get("serventEntities") or {}).get("nodes", [])
    if servents:
        print(f"Entities: {len(servents)}")
        for srv in servents:
            entity_id = srv.get("entityId") or "pending"
            print(f"  [{srv.get('entityType', '?')}] {srv.get('name', '?')} ({entity_id})")

    return 0


# ---------------------------------------------------------------------------
# webhook command
# ---------------------------------------------------------------------------


def _webhook_fire_request(
    base_url: str,
    app_name: str,
    webhook_path: str,
    method: str = "POST",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
    token: str | None = None,
    timeout: float = 10.0,
) -> tuple[int, str]:
    """Fire a webhook against the running instance.

    Returns:
        A (status_code, response_body) tuple.

    Raises:
        OpsClientError: Human-readable message on connection failure.

    """
    # Build the webhook URL
    url = f"{base_url}/apps/{app_name}/{webhook_path}"

    # Add query params if present
    if query:
        url = f"{url}?{urllib.parse.urlencode(query)}"

    # Prepare headers
    req_headers: dict[str, str] = headers or {}
    if "Content-Type" not in req_headers and body:
        req_headers["Content-Type"] = "application/json"

    if token:
        req_headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            response_body = resp.read().decode("utf-8", errors="replace")
            return resp.status, response_body
    except urllib.error.HTTPError as exc:
        error_body = b""
        try:
            error_body = exc.read()
        except Exception:  # noqa: BLE001
            pass
        response_body = error_body.decode("utf-8", errors="replace")
        return exc.code, response_body
    except urllib.error.URLError as exc:
        raise OpsClientError(f"Cannot connect to Domovoy at {base_url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise OpsClientError("Request to webhook timed out") from exc


def run_webhook_fire(
    config: str,
    url: str | None,
    token: str | None,
    webhook_spec: str,
    *,
    method: str = "POST",
    body: bytes | None = None,
    headers: list[str] | None = None,
    query: list[str] | None = None,
    sign_hmac: bool = False,
    sign_hmac_secret: str | None = None,
    sign_hmac_header: str = "X-Hub-Signature-256",
    sign_hmac_prefix: str = "sha256=",
) -> int:
    """Implement ``domovoy webhook fire <app>/<path> ...``.

    Args:
        config: Path to config file.
        url: Base URL override.
        token: Bearer token override.
        webhook_spec: "<app_name>/<webhook_path>" specification.
        method: HTTP method (GET, POST, etc.).
        body: Raw request body bytes.
        headers: List of "key:value" header strings to parse and add.
        query: List of "key=value" query param strings to parse and add.
        sign_hmac: Whether to compute and add HMAC signature.
        sign_hmac_secret: Secret for HMAC (plain string or vault key).
        sign_hmac_header: Header name for HMAC (default: X-Hub-Signature-256).
        sign_hmac_prefix: Prefix for HMAC value (default: sha256=).

    Returns:
        Exit code (0 on success, 1 on webhook error, 2 on connection/config error).

    """
    # Parse webhook_spec
    try:
        app_name, webhook_path = webhook_spec.split("/", 1)
    except ValueError:
        print(f"Error: webhook spec must be 'app_name/webhook_path', got '{webhook_spec}'", file=sys.stderr)
        return 2

    # Resolve connection
    try:
        base_url, resolved_token = _resolve_connection(config, url, token)
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    # Use provided token if given, otherwise use resolved token
    auth_token = token if token is not None else resolved_token

    # Parse headers
    parsed_headers: dict[str, str] = {}
    if headers:
        for hdr in headers:
            if ":" not in hdr:
                print(f"Error: header must be 'key:value', got '{hdr}'", file=sys.stderr)
                return 2
            key, val = hdr.split(":", 1)
            parsed_headers[key.strip()] = val.strip()

    # Parse query params
    parsed_query: dict[str, str] = {}
    if query:
        for qry in query:
            if "=" not in qry:
                print(f"Error: query param must be 'key=value', got '{qry}'", file=sys.stderr)
                return 2
            key, val = qry.split("=", 1)
            parsed_query[key.strip()] = val.strip()

    # Handle HMAC signing
    if sign_hmac:
        if body is None:
            body = b""

        if sign_hmac_secret is None:
            print("Error: --sign-hmac requires --secret", file=sys.stderr)
            return 2

        # Resolve secret from vault if needed
        secret_value = sign_hmac_secret
        if sign_hmac_secret.startswith("!secret "):
            # Try to resolve from vault
            secret_key = sign_hmac_secret[len("!secret ") :]
            try:
                import yaml  # noqa: PLC0415

                data = yaml.safe_load(Path(config).read_text()) or {}
                secrets_cfg = data.get("secrets") or {}
                secrets_file = secrets_cfg.get("file")
                if not secrets_file:
                    print(f"Error: no secrets.file configured in {config}", file=sys.stderr)
                    return 2

                from domovoy.core.services.secrets.vault import SecretsVault  # noqa: PLC0415

                config_dir = str(Path(config).parent)
                secrets_path = (
                    Path(secrets_file) if Path(secrets_file).is_absolute() else Path(config_dir) / secrets_file
                )
                vault_password_file = secrets_cfg.get("vault_password_file")
                pass_file = None
                if vault_password_file:
                    pp = (
                        Path(vault_password_file)
                        if Path(vault_password_file).is_absolute()
                        else Path(config_dir) / vault_password_file
                    )
                    pass_file = str(pp) if pp.exists() else None
                vault = SecretsVault(str(secrets_path), password_file=pass_file)
                secret_value = vault.get(secret_key)
            except Exception as exc:  # noqa: BLE001
                print(f"Error: could not resolve secret '{secret_key}' from vault: {exc}", file=sys.stderr)
                return 2

        # Compute HMAC-SHA256
        import hashlib  # noqa: PLC0415
        import hmac as hmac_module  # noqa: PLC0415

        signature = hmac_module.new(
            secret_value.encode("utf-8"),
            body,
            hashlib.sha256,
        ).hexdigest()

        parsed_headers[sign_hmac_header] = f"{sign_hmac_prefix}{signature}"

    # Fire the webhook
    try:
        status, response_body = _webhook_fire_request(
            base_url,
            app_name,
            webhook_path,
            method=method,
            body=body,
            headers=parsed_headers or None,
            query=parsed_query or None,
            token=auth_token,
        )
    except OpsClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    # Print result
    print(f"{method} /apps/{app_name}/{webhook_path}  →  HTTP {status}")
    if response_body:
        print(f"\n{response_body}")
    print()

    return 0 if 200 <= status < 300 else 1
