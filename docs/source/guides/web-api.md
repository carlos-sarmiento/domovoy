# Web API Guide

Domovoy includes a built-in GraphQL API for monitoring and managing running
apps, a live log stream (SSE), and an opt-in MCP (Model Context Protocol)
endpoint for LLM clients. The API is configurable via `config.yml` and runs on
port 8081 by default.

## Configuration

The web API is configured through the `webapi` section in `config.yml`:

```yaml
webapi:
  port: 8081 # default
  address: 127.0.0.1 # default
  auth_token: "your-web-token" # required by default for GraphQL, webhooks, and log stream
  graphql:
    enabled: true # default
    auth_required: true # default; set false to disable bearer auth
  webhooks:
    enabled: true # default
    auth_required: true # default; set false to disable bearer auth
    # auth_token: "your-webhook-token" # optional override for webhook requests
  log_stream:
    enabled: false # default; opt-in live log stream (SSE)
    auth_required: true # default; set false to disable bearer auth
    # auth_token: "override-token" # optional override; falls back to webapi.auth_token
    subscriber_queue_size: 1000 # per-client queue depth; old entries dropped for slow clients
    keepalive_interval: 15.0 # seconds between SSE keepalive comments (0 to disable)
  mcp:
    enabled: false # default; opt-in
    auth_required: true # default; set false to disable bearer auth
    auth_token: "your-mcp-token" # required when enabled and auth_required is true
    instance_name: "domovoy" # MCP Server name (per-deployment disambiguator)
    require_activation: true # gate the catalog behind a single `activate` tool
    enable_fire_event: false # default; opt-in generic fire_event tool
    log_level: DEBUG # ring buffer capture level; default DEBUG
    log_buffer_size: 5000 # ring buffer capacity; default 5000
  dashboard:
    enabled: false # default; opt-in single-page web dashboard at /
```

GraphQL, webhooks, log stream, MCP, and the dashboard can be independently
enabled or disabled.
Bearer authentication is required by default for every enabled endpoint regardless
of which address the server binds to. Set the endpoint's `auth_required` flag to
`false` only when another trusted layer provides equivalent protection.

Binding is configured separately through `webapi.address`; Domovoy does not add
extra policy gates based on the selected bind address.

When no `webapi` section is present, GraphQL and webhooks are enabled by
default on `127.0.0.1:8081`, log stream and MCP are disabled, and the enabled
endpoints still require an auth token. When all endpoints are disabled, no HTTP
server starts.

## Health Check

Domovoy exposes an **unauthenticated** health probe at:

```text
GET http://domovoy-host:8081/healthz
```

It is intended for Docker healthchecks, systemd watchdogs, Uptime Kuma, or an
HA REST binary sensor. The endpoint is always mounted whenever the web API
server is running, bypasses bearer authentication, and contains no sensitive
data (no logs, no config, no secrets).

Example response:

```json
{
  "status": "ok",
  "uptime_s": 12345.6,
  "version": "0.1.0",
  "hass_connected": true,
  "apps": { "running": 12, "failed": 0, "total": 12 }
}
```

| Field            | Type            | Description                                                                      |
| ---------------- | --------------- | -------------------------------------------------------------------------------- |
| `status`         | `String`        | `"ok"`; `"degraded"` when HA is configured but disconnected or an app is FAILED. |
| `uptime_s`       | `Float`         | Seconds since the engine started.                                                |
| `version`        | `String`        | Installed Domovoy package version (`"unknown"` if not installed as a package).   |
| `hass_connected` | `Boolean\|null` | `true`/`false` for the HA connection; `null` when HA is not configured.          |
| `apps`           | `Object`        | App counts: `running`, `failed`, and `total`.                                    |

The HTTP status is always `200` — `/healthz` is a liveness + info probe, not a
readiness gate. Monitors that should alert on failed apps or a lost HA
connection should inspect the `status` field in the body.

## OpenAPI Document

The web API describes itself at:

```text
GET http://domovoy-host:8081/.well-known/openapi.json
```

`GET` and `HEAD` return an OpenAPI 3.1 document with
`Cache-Control: public, max-age=300`; other methods answer `405`. Like
`/healthz`, it is always mounted, bypasses bearer authentication and contains
no secrets. It lists only the parts enabled in this instance's `webapi`
configuration (GraphQL, webhooks, log stream, MCP, metrics); the dashboard's
UI routes are not part of it.

## Prometheus Metrics

Domovoy can expose engine counters in Prometheus text exposition format at:

```text
GET http://domovoy-host:8081/metrics
```

It is **opt-in** and off by default — enable it with:

```yaml
webapi:
  metrics:
    enabled: true
```

Like `/healthz`, the endpoint is **unauthenticated** for scraper convenience
and contains no sensitive data (no logs, no config, no secrets — only numeric
counters). It is hand-rendered with no client library and is cheap to scrape.

Example output:

```text
# HELP domovoy_app_count Total number of registered apps.
# TYPE domovoy_app_count gauge
domovoy_app_count 12

# HELP domovoy_app_running Apps in RUNNING state.
# TYPE domovoy_app_running gauge
domovoy_app_running 11

# HELP domovoy_app_failed Apps in FAILED state.
# TYPE domovoy_app_failed gauge
domovoy_app_failed 1

# HELP domovoy_callback_invocations_total Total callback invocations across all apps.
# TYPE domovoy_callback_invocations_total counter
domovoy_callback_invocations_total 1247

# HELP domovoy_callback_errors_total Total callback errors across all apps.
# TYPE domovoy_callback_errors_total counter
domovoy_callback_errors_total 3

# HELP domovoy_engine_uptime_seconds Engine uptime in seconds.
# TYPE domovoy_engine_uptime_seconds gauge
domovoy_engine_uptime_seconds 3600.50

# HELP domovoy_reloads_total Total number of hot reloads.
# TYPE domovoy_reloads_total counter
domovoy_reloads_total 5

# HELP domovoy_hass_connected Home Assistant connection state (1 = connected, 0 = disconnected).
# TYPE domovoy_hass_connected gauge
domovoy_hass_connected 1
```

| Metric                                     | Type    | Description                                                             |
| ------------------------------------------ | ------- | ----------------------------------------------------------------------- |
| `domovoy_app_count`                        | gauge   | Total registered apps.                                                  |
| `domovoy_app_running`                      | gauge   | Apps in RUNNING state.                                                  |
| `domovoy_app_failed`                       | gauge   | Apps in FAILED state.                                                   |
| `domovoy_callback_invocations_total`       | counter | Sum of `times_called` across all callbacks in all apps.                 |
| `domovoy_callback_errors_total`            | counter | Callbacks that have errored at least once (`last_error_datetime`).      |
| `domovoy_engine_uptime_seconds`            | gauge   | Seconds since engine start.                                             |
| `domovoy_reloads_total`                    | counter | Hot-reload cascades since engine start.                                 |
| `domovoy_event_loop_blocks_total`          | counter | Event-loop stalls attributed to apps ([Loop Monitor](loop-monitor.md)). |
| `domovoy_event_loop_blocked_seconds_total` | counter | Seconds of event-loop stall attributed to apps.                         |
| `domovoy_hass_connected`                   | gauge   | `1` connected, `0` disconnected; no value line when HA not configured.  |

Note: counters reset on engine restart (they are in-memory); use Prometheus
`rate()`/`increase()` which handle counter resets natively. For most single-home
users the [Domovoy Health device](../guides/health-device.md) plus HA's own
long-term statistics cover the graphing need without running Prometheus.

## Dashboard

Domovoy ships a built-in, single-page operational dashboard served at the root
path:

```text
GET http://domovoy-host:8081/
```

It shows every app with its status (red if failed), an expandable per-app
callback table (times called, last call, last error, next run, filter/timer
detail), recent hot-reload events, an engine/health summary, and a filterable
recent-log pane. Actions: **Restart** and **Reload** per app, plus engine
**Shutdown** behind a confirmation prompt. The UI is a restrained operational
layout that works on desktop and phone; no GraphiQL knowledge is required.

It is **opt-in** and off by default — enable it with:

```yaml
webapi:
  auth_token: "your-web-token" # the GraphQL bearer token the page will use
  dashboard:
    enabled: true
```

The dashboard requires `webapi.graphql.enabled` (its only data/action channel);
enabling it with GraphQL disabled is a config error.

### How the security boundary works

The HTML page and the vendored `htmx` asset (`/static/htmx.min.js`) are served
**unauthenticated** — they are static files that contain no engine data, no
config, and no secrets. Every read and every mutating action (restart, reload,
shutdown) is performed by the page's JavaScript against the existing
**authenticated** GraphQL endpoint. So the security boundary stays exactly where
it already is: on `/graphql`. There is no separate dashboard auth token and no
new middleware.

### Token UX

The page needs the GraphQL bearer token to call the API. Supply it once as a
query parameter:

```text
http://domovoy-host:8081/?token=your-web-token
```

The page stores the token in the browser's `localStorage`, then immediately
strips it from the URL via `history.replaceState` (so it does not sit in the
address bar or get copy-pasted/bookmarked), and sends it as
`Authorization: Bearer` on every GraphQL call. On a `401`/`403` (a bad or
rotated token) the stored token is cleared and a minimal token-entry prompt is
shown. A **Sign out** button clears the stored token on demand.

This is an acceptable trade-off for a single-user LAN deployment. Note that
query-parameter tokens can land in reverse-proxy or web-server access logs —
prefer typing the token into the in-page prompt if that is a concern, and rotate
`webapi.auth_token` if a `?token=` URL was logged.

### Frontend and vendoring

The frontend uses [htmx](https://htmx.org), **vendored into the repository** at
`domovoy/core/services/webapi/static/htmx.min.js` (pinned to a specific
version; see the comment at the top of that file). There is **no CDN at runtime,
no npm, and no build step**. Because this backend is a JSON GraphQL API, the
page's data-fetching and mutating logic is plain `fetch()` rather than
htmx's HTML-over-the-wire model.

## Endpoint

```text
POST http://domovoy-host:8081/graphql
```

The endpoint accepts standard GraphQL queries and mutations.

## Queries

Use queries to inspect registered apps, callbacks, and recent logs.

### List All Applications

```graphql
{
  applications {
    appName
    status
    className
    filepath
    moduleName
  }
}
```

### Get a Specific Application

```graphql
{
  application(appName: "my_app") {
    appName
    status
    callbacks {
      nodes {
        id
        callback
        callbackType
        isRegistered
        timesCalled
        lastCallDatetime
        lastErrorDatetime
      }
      count
    }
  }
}
```

### Query Logs

```graphql
{
  logs(level: ERROR, limit: 50) {
    nodes {
      timestamp
      level
      message
      appName
      loggerName
    }
    count
  }
}
```

Filter logs by app and level:

```graphql
{
  logs(appName: "my_app", level: WARNING, limit: 20) {
    nodes {
      timestamp
      level
      message
    }
    count
  }
}
```

Per-app logs are also available on the `Application` type:

```graphql
{
  application(appName: "my_app") {
    appName
    logs(level: DEBUG, limit: 10) {
      nodes {
        timestamp
        level
        message
      }
      count
    }
  }
}
```

## Mutations

Mutations perform explicit control actions against the running Domovoy instance.

### Shutdown

Initiate a graceful shutdown of the Domovoy instance:

```graphql
mutation {
  shutdown {
    success
    message
  }
}
```

### Restart App

Restart a single app by name — terminate and re-run its `initialize()`. This is
the same engine path the MCP `restart_app` tool uses; it does **not** re-import
the module (that is what `reloadApp` does). This mutation backs the dashboard's
per-app **Restart** button.

```graphql
mutation {
  restartApp(appName: "my_app") {
    success
    message
    appName
    status # app lifecycle status after the restart (RUNNING or FAILED)
  }
}
```

### Reload App / Reload File

Hot-reload an app or file on demand — re-imports the module through the exact
same cascade the file watcher uses (unlike `restartApp`). These back the
dashboard's per-app **Reload** button.

```graphql
mutation {
  reloadApp(appName: "my_app") {
    success
    message
  }
}
```

`reloadFile(path: "...")` is the file-path equivalent.

## Types

The schema exposes app, callback, and log objects.

### Application

| Field        | Type                    | Description                |
| ------------ | ----------------------- | -------------------------- |
| `appName`    | `String`                | Unique app name            |
| `className`  | `String`                | Python class name          |
| `filepath`   | `String`                | Source file path           |
| `moduleName` | `String`                | Python module name         |
| `status`     | `String`                | Lifecycle status           |
| `callbacks`  | `AppCallbackConnection` | App's registered callbacks |
| `logs`       | `LogConnection`         | App's log entries          |

### Callback Types

All callback types share a common interface:

| Field               | Type                   | Description                                           |
| ------------------- | ---------------------- | ----------------------------------------------------- |
| `id`                | `String`               | Callback ID                                           |
| `callback`          | `String`               | Callback function name                                |
| `isRegistered`      | `Boolean`              | Whether callback is active                            |
| `callbackType`      | `String`               | Type: scheduler, event, webhook                       |
| `timesCalled`       | `Int`                  | Total invocation count                                |
| `lastCallDatetime`  | `DateTime`             | Last successful call                                  |
| `lastErrorDatetime` | `DateTime`             | Last error occurrence                                 |
| `invocations`       | `[CallbackInvocation]` | Bounded invocation history (arg: `limit`, default 20) |

Additional fields by type:

- **SchedulerCallback**: `trigger`, `start`,
  `job { nextRunAt, isPendingOnScheduler }`
- **EventCallback**: `events` (list of event names)
- **WebhookCallback**: `webhookPath`

### CallbackInvocation

Per-callback invocation history answers "why did (or didn't) this
callback fire?". Records are newest-first and bounded by the top-level
`callback_history` config (see the configuration guide).

| Field            | Type       | Description                                                      |
| ---------------- | ---------- | ---------------------------------------------------------------- |
| `timestamp`      | `DateTime` | When the invocation was attempted                                |
| `callbackId`     | `String`   | Callback ID                                                      |
| `outcome`        | `String`   | `ok` / `error` / `skipped_*` (see below)                         |
| `durationMs`     | `Float`    | Wall-clock duration (null for skips that never ran)              |
| `triggerSummary` | `String`   | Short human-readable trigger description                         |
| `payload`        | `String`   | Truncated repr of the trigger args/kwargs (null if not captured) |
| `exceptionRepr`  | `String`   | Exception repr on failure                                        |
| `tracebackTail`  | `String`   | Tail of the traceback on failure                                 |
| `skipReason`     | `String`   | Why the callback was skipped (for skipped outcomes)              |

Outcomes:

| Outcome               | Meaning                                                            |
| --------------------- | ------------------------------------------------------------------ |
| `ok`                  | The callback ran and returned                                      |
| `error`               | The callback raised                                                |
| `skipped_not_running` | The app was not `RUNNING` when the trigger fired                   |
| `skipped_filtered`    | A listener filter, `when=` guard, or rate control dropped it       |
| `skipped_overlap`     | A scheduled run was due while the previous run was still in flight |
| `skipped_missed`      | The scheduler declined a run that started too late                 |

Example:

```graphql
query {
  application(appName: "heating") {
    callbacks {
      nodes {
        id
        invocations(limit: 5) {
          timestamp
          outcome
          durationMs
          skipReason
          exceptionRepr
        }
      }
    }
  }
}
```

### LogLevel Enum

Available log levels for filtering: `TRACE`, `DEBUG`, `INFO`, `WARNING`,
`ERROR`, `CRITICAL`

### LogEntry

| Field        | Type       | Description              |
| ------------ | ---------- | ------------------------ |
| `timestamp`  | `DateTime` | When the log was created |
| `level`      | `String`   | Log level                |
| `message`    | `String`   | Log message              |
| `appName`    | `String`   | Originating app (if any) |
| `loggerName` | `String`   | Logger name              |

## Live Log Stream (SSE)

Domovoy exposes a live log stream at `GET /logs/stream` using
[Server-Sent Events](https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events)
(SSE). This is **opt-in** — set `webapi.log_stream.enabled: true` in
`config.yml`. It is the HTTP-native delivery channel consumed by the dashboard
and by `domovoy logs --follow`.

### SSE endpoint

```text
GET http://domovoy-host:8081/logs/stream
```

### MCP authentication

When `auth_required: true` (default), the endpoint accepts a bearer token in
**either** form:

- `Authorization: Bearer <token>` header (primary, used by `fetch` and
  EventSource polyfills)
- `?token=<token>` query parameter (fallback for the built-in browser
  `EventSource` which cannot set custom headers)

The token resolves from `webapi.log_stream.auth_token`, falling back to the
shared `webapi.auth_token`. Set `auth_required: false` only when a trusted
layer already protects the endpoint.

### Query Parameters

All parameters are optional and can be combined:

| Parameter  | Description                                                                  |
| ---------- | ---------------------------------------------------------------------------- |
| `app_name` | Filter to a specific app (exact match or `MyApp.app_name` suffix match).     |
| `level`    | Minimum log level: `TRACE`, `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`. |
| `contains` | Case-insensitive substring filter on the log message.                        |

### SSE Event Format

Each event is a standard SSE frame. Two event types are emitted:

**Log entry** (unnamed event — `message` type in EventSource):

```text
data: {"timestamp":"2024-01-01T12:00:00+00:00","level":"INFO","logger_name":"my_app","app_name":"my_app","message":"sensor updated"}

```

**Drop notice** (slow-client signal):

```text
event: dropped
data: {"type":"dropped_log_entries","dropped_count":5}

```

**Keepalive** (SSE comment, invisible to EventSource):

```text
: keepalive

```

### Slow-Client Behavior

Each connected client has its own bounded `asyncio.Queue`
(`subscriber_queue_size`, default 1000). When the queue is full because a
client can't keep up with the log rate, the oldest pending entry is evicted
and a `event: dropped` frame is emitted as soon as the client catches up.
This prevents a lagging client from exerting memory pressure on the engine.

### Example: Browser EventSource

```javascript
// With header auth (requires a fetch-based EventSource polyfill):
const source = new EventSourcePolyfill("http://localhost:8081/logs/stream?level=WARNING", {
  headers: { "Authorization": "Bearer your-token" }
});

// With query-param fallback (built-in EventSource):
const source = new EventSource("http://localhost:8081/logs/stream?token=your-token&level=WARNING");

source.addEventListener("message", (event) => {
  const entry = JSON.parse(event.data);
  console.log(entry.timestamp, entry.level, entry.message);
});

source.addEventListener("dropped", (event) => {
  const notice = JSON.parse(event.data);
  console.warn(`Dropped ${notice.dropped_count} log entries (slow client)`);
});
```

### Example: curl

```bash
curl -N -H "Authorization: Bearer your-token" \
  "http://localhost:8081/logs/stream?level=WARNING&app_name=my_app"
```

### Relationship to MCP tail_logs

`McpTools.tail_logs` (fully tested, not exposed as an MCP tool) uses the same
`RingBufferHandler.subscribe()` machinery under the hood. The SSE endpoint is the
primary live-streaming consumer for browser and CLI clients. The MCP path remains
deferred until major CLI agent clients surface `notifications/message` to the
model.

## MCP Server

Domovoy can expose its engine to MCP (Model Context Protocol) clients via the
official `mcp` Python SDK (`mcp>=1.10.0`). MCP is **opt-in** — set
`webapi.mcp.enabled: true` in `config.yml` to mount the `/mcp` route.

### MCP Endpoint

```text
POST   http://domovoy-host:8081/mcp
GET    http://domovoy-host:8081/mcp
DELETE http://domovoy-host:8081/mcp
```

The transport is Streamable HTTP from the official MCP SDK.

### Authentication

When MCP is enabled, `auth_required` defaults to `true`. In that mode,
`auth_token` is required and the server refuses to start if it is missing. Every
request to `/mcp` must include:

```text
Authorization: Bearer <token>
```

The token is compared in constant time on every request. `auth_token` can be a
plain string or a `SecretRef`. Set `webapi.mcp.auth_required: false` to disable
bearer authentication for MCP.

### Tools

| Tool                        | Mutating? | Description                                                                                          |
| --------------------------- | --------- | ---------------------------------------------------------------------------------------------------- |
| `list_apps`                 | no        | List all registered apps; optional `status` filter.                                                  |
| `get_app`                   | no        | One app's detail by name + per-kind callback counts.                                                 |
| `list_callbacks`            | no        | All callbacks for an app, with `times_called`, `last_call_datetime`, `last_error_datetime`.          |
| `get_callback_history`      | no        | Per-callback invocation history (`app_name`, `callback_id`, `limit`): "why did/didn't X fire?".      |
| `get_logs`                  | no        | Filtered ring-buffer query (`app_name`, `level`, `since`, `contains`, `limit`).                      |
| `find_failing_apps`         | no        | Apps in FAILED state, each with up to N recent error log lines (default 5, max 50).                  |
| `get_engine_stats`          | no        | App counts by status + total registered callback count.                                              |
| `get_recent_reloads`        | no        | Recent hot-reload events: outcome, per-app results, `old_code_still_running`.                        |
| `list_servent_entities`     | no        | Servent entities created by apps; optional `app_name` filter.                                        |
| `get_entity_state`          | no        | Cached HA state for one entity: value, attributes, `last_changed`. Error if HA disabled.             |
| `search_entities`           | no        | Substring search over entity id, friendly name, area, and labels; up to 50 results.                  |
| `get_app_source`            | no        | Source file contents of a registered app. Path-contained to app directory; truncates at 100 KB.      |
| `list_webhooks`             | no        | All registered webhook routes across all apps: path, methods, auth flag.                             |
| `get_recent_errors_summary` | no        | Grouped ERROR+ counts per app over the last N hours with first/last occurrence and a sample message. |
| `get_entity_history`        | no        | HA recorder state history for one entity; `hours` look-back window (default 1, max 72).              |
| `list_app_actions`          | no        | Opt-in app actions exposed via `meta.expose_mcp_action`: name, description, params schema.           |
| `invoke_app_action`         | yes       | Run an exposed app action. Requires `confirm: true`; args validated against the action schema.       |
| `fire_event`                | yes       | Fire a custom HA event. Config-gated (`enable_fire_event`), off by default; requires `confirm`.      |
| `reload`                    | yes       | Hot-reload an app/file by `target`; re-imports the module, unlike `restart_app`.                     |
| `restart_app`               | yes       | Terminate + reinitialize a single app by name. Idempotent on already-failed apps.                    |
| `shutdown_engine`           | yes       | Shut down Domovoy entirely. Requires explicit `confirm: true` argument.                              |

A `tail_logs` streaming helper exists in the codebase but is not exposed in the
request/response MCP tool list. Use `domovoy logs --follow` for human live log
tailing. If an agent-facing log stream is needed, prefer a bounded-poll
request/response tool over a streaming notification path unless the target MCP
client is known to surface server notifications to the model.

### App actions — letting an agent act

The MCP server can *act*, not just inspect, but only through an **opt-in
registry**: an agent never gets blanket service-call access. An app exposes
chosen actions from `initialize()`:

```python
from dataclasses import dataclass

@dataclass
class SetModeParams:
    mode: str          # required
    minutes: int = 0   # optional

class HouseModes(AppBase[HouseModesConfig]):
    async def initialize(self) -> None:
        self.meta.expose_mcp_action(
            "set_house_mode",
            self._set_mode,
            description="Set the whole-house mode",
            params=SetModeParams,   # dataclass -> JSON schema
        )

    async def _set_mode(self, *, params: SetModeParams) -> str:
        return f"House mode set to {params.mode}"
```

- **Discovery.** `list_app_actions(app_name=None)` returns every exposed action
  with its `description` and `params_schema`.
- **Invocation.** `invoke_app_action(app_name, action, args, confirm=true)` runs
  one. `confirm: true` is mandatory; `args` is validated against the action's
  schema before the callback runs. Structured error codes: `unknown_app`,
  `unknown_action`, `invalid_params`, `action_error`.
- **Safety.** Nothing is exposed unless an app registers it. Actions run through
  the normal callback instrumentation, so failures are logged, recorded in
  callback history (id `action-<name>`), and returned as a structured error —
  the app and server survive. Actions are stored on the app wrapper, so they are
  cleared automatically on hot reload and termination.
- **`fire_event`.** The generic `fire_event(event, data, confirm=true)` tool
  fires a custom HA event and can drive any HA automation. Because it is an
  unbounded escape hatch, it is **config-gated and off by default** — it is
  neither advertised nor invokable unless `webapi.mcp.enable_fire_event: true`
  and HA is configured. Prefer a specific app action when one exists.

All action tools sit behind the same bearer auth and activation gate as every
other MCP tool.
