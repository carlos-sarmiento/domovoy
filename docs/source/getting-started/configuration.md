# Configuration Reference

Domovoy is configured through a YAML file (default: `config.yml`).

## Required Settings

```yaml
# File suffix for app files (apps must end with this + .py)
app_suffix: _apps

# Path to directory containing app files
app_path: ./apps

# Timezone for scheduling operations
timezone: America/New_York

# Auto-install dependencies from pyproject.toml (project dependencies only,
# excluding dev groups) and requirements*.txt files
install_pip_dependencies: true
```

## Optional Settings

```yaml
# Home Assistant WebSocket URL (optional — omit to run without HA)
hass_url: "wss://your-home-assistant:8123"

# Home Assistant Long-Lived Access Token (optional — omit to run without HA)
hass_access_token: "your-token-here"
```

:::{note} When `hass_url` and `hass_access_token` are not configured, Domovoy
runs without Home Assistant integration. Apps can still use webhooks,
scheduling, and other non-HA features. Calling `hass.*` methods in this mode
raises `DomovoyHassNotEnabledError`. Use `self.hass.is_enabled()` to check at
runtime. :::

## Astral Configuration

For sunrise/sunset scheduling, configure your location:

```yaml
astral:
  name: My Home
  region: My Region
  timezone: America/New_York
  latitude: 40.7128
  longitude: -74.0060
```

## Logging Configuration

Domovoy uses a hierarchical logging system with multiple handlers.

### Basic Example

```yaml
logs:
  _base:
    handlers:
      - StreamLoggingHandler:
          log_level: info
          stream: "stdout"
```

### Full Example

```yaml
logs:
  # Base configuration applied to all loggers
  _base:
    handlers:
      - StreamLoggingHandler:
          log_level: info
          stream: "stdout"

  # Default configuration for apps (overrides _base for apps)
  _default:
    handlers:
      - FileLoggingHandler:
          filename: "apps.log"
          log_level: debug

  # Per-app configuration (by app name)
  my_specific_app:
    handlers:
      - StreamLoggingHandler:
          log_level: debug
          stream: "stderr"
      - FileLoggingHandler:
          filename: "my_app.log"
          log_level: trace
```

### Available Handlers

Domovoy can write logs to local streams, files, or OpenObserve.

#### StreamLoggingHandler

Outputs to console (stdout or stderr):

```yaml
- StreamLoggingHandler:
    log_level: info # trace, debug, info, warning, error
    stream: "stdout" # stdout or stderr
```

#### FileLoggingHandler

Outputs to a file:

```yaml
- FileLoggingHandler:
    filename: "app.log"
    log_level: debug
```

#### OpenObserveLoggingHandler

Sends logs to OpenObserve (remote logging service):

```yaml
- OpenObserveLoggingHandler:
    log_level: info
    endpoint: "https://your-openobserve-instance"
    organization: "your-org"
    stream: "your-stream"
    username: "your-username"
    password: "your-password"
```

### Log Levels

From most to least verbose:

1. `trace` - Very detailed debugging
2. `debug` - Debugging information
3. `info` - General information
4. `warning` - Warning messages
5. `error` - Error messages

## Web API

Domovoy runs a built-in web API that provides:

- **GraphQL endpoint** at `/graphql` for querying app status, callbacks, and
  logs
- **Webhook endpoints** at `/apps/{app_name}/{webhook_path}` for receiving HTTP
  requests
- **MCP endpoint** at `/mcp` for Model Context Protocol clients (opt-in)

The web API is configurable through the `webapi` section in `config.yml`:

```yaml
webapi:
  port: 8081 # default
  address: 127.0.0.1 # default
  auth_token: "your-web-token" # required by default for GraphQL and webhooks
  graphql:
    enabled: true # default
    auth_required: true # default; set false to disable bearer auth
  webhooks:
    enabled: true # default
    auth_required: true # default; set false to disable bearer auth
    # auth_token: "your-webhook-token" # optional override for webhook requests
  mcp:
    enabled: false # default; opt-in
    auth_required: true # default; set false to disable bearer auth
    auth_token: "your-mcp-token" # required when enabled and auth_required is true
    instance_name: "domovoy" # MCP Server name; set per-deployment for multi-instance setups
    require_activation: true # default; gates the catalog behind a single `activate` tool
    log_level: DEBUG # ring buffer capture level; default DEBUG
    log_buffer_size: 5000 # ring buffer capacity in entries; default 5000
```

When no `webapi` section is present, GraphQL and webhooks are enabled on
`127.0.0.1:8081`, MCP is disabled, and enabled endpoints require bearer
authentication by default.

GraphQL, webhooks, and MCP can be independently enabled or disabled. When all
three are disabled, no HTTP server starts at all.

:::{warning} If an app calls `listen_webhook()` while webhooks are disabled,
`DomovoyWebhooksDisabledError` is raised and the app enters FAILED state. :::

### MCP Server

When `webapi.mcp.enabled: true`, Domovoy mounts a Model Context Protocol server
at `/mcp` using the official `mcp` Python SDK (Streamable HTTP transport).

- `auth_token` is required when MCP is enabled and `auth_required` is true.
  It can be a plain string or a `SecretRef`.
- All `/mcp` requests must include `Authorization: Bearer <token>`
  (constant-time compared).
- Set `webapi.mcp.auth_required: false` to disable bearer authentication for
  MCP.
- Plain-string token changes require a Domovoy restart. `SecretRef` tokens are
  resolved through the configured secrets vault.
- `log_level` (default `DEBUG`) and `log_buffer_size` (default `5000`) configure
  the shared `RingBufferHandler` that backs both `get_logs` and GraphQL `logs`.
  Records below `log_level` never enter the buffer. Set `log_level: trace` to
  make TRACE-level records visible to MCP — but bump `log_buffer_size`
  accordingly because TRACE produces ~700 records per startup with a handful of
  apps.
- `instance_name` (default `"domovoy"`) becomes the MCP `Server(name=...)`
  surfaced in the `initialize` response. Set per-deployment so agents connected
  to multiple Domovoys can disambiguate them.
- `require_activation` (default `true`) hides the 9 real tools behind a single
  `activate` tool. Agents must call `activate` once per session before the
  catalog expands (via `notifications/tools/list_changed`). Set to `false` for
  test fixtures or aggregator clients that flatten tool catalogs.

The MCP server exposes read-only tools (`list_apps`, `get_app`,
`list_callbacks`, `get_callback_history`, `get_logs`, `find_failing_apps`,
`get_engine_stats`) and mutating tools (`restart_app`, `shutdown_engine`). See
the Web API guide for details.

## Callback Invocation History

Domovoy keeps a bounded per-callback ring of invocation records so you can
answer "why did (or didn't) this callback fire?". Each
record has a timestamp, duration, outcome (`ok` / `error` /
`skipped_not_running` / `skipped_filtered` / `skipped_overlap` /
`skipped_missed`), trigger summary, truncated payload,
and — on failure — an exception repr plus traceback tail. Skips are recorded
too, so an automation that silently did not run still leaves an explanation.

History is configured with a top-level `callback_history` section (all fields
optional):

```yaml
callback_history:
  enabled: true # false disables all capture; hot path stays cheap
  per_callback_size: 20 # records retained per callback
  capture_payload: true # false omits args/kwargs but keeps outcome + timing
  payload_max_chars: 1024 # per-record cap for trigger summary + payload
  traceback_tail_max_chars: 2048 # per-record cap for the retained traceback tail
  max_total_records: 10000 # engine-wide record cap (0 disables)
```

Records surface through GraphQL (`callbacks.nodes { invocations { ... } }`) and
the MCP `get_callback_history(app_name, callback_id, limit)` tool. History lives
in memory and resets on app reload / engine restart.

## App-Failure Notifications

When an app enters FAILED status, Domovoy can push a notification into Home
Assistant (a persistent notification, an optional mobile push, and a
`domovoy_app_failed` HA event). All delivery is HA-down-tolerant.

```yaml
notifications:
  on_app_failed: true           # default; false disables all delivery
  persistent_notification: true # default
  notify_service: null          # optional: "notify.mobile_app_pixel"
  throttle: "15m"               # default per-(app, phase) suppress window
```

See the [App-Failure Notifications guide](../guides/notifications.md) for details.

## Loop Monitor

Detects app code that blocks the shared event loop, logs an ERROR on the
offending app with the blocking line, and pushes a throttled HA notification
through the `notifications` channels. On by default.

```yaml
loop_monitor:
  enabled: true           # default
  threshold_seconds: 0.5  # report stalls at least this long
  notify: true            # HA notification for app-attributed stalls
```

See the [Loop Monitor guide](../guides/loop-monitor.md) for details.

## Complete Example

```yaml
app_suffix: _apps
app_path: ./apps
timezone: America/New_York
install_pip_dependencies: true

# Home Assistant (optional — remove these lines to run without HA)
hass_url: "wss://homeassistant.local:8123"
hass_access_token: "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."

astral:
  name: Home
  region: New York
  timezone: America/New_York
  latitude: 40.7128
  longitude: -74.0060

logs:
  _base:
    handlers:
      - StreamLoggingHandler:
          log_level: info
          stream: "stdout"

  _default:
    handlers:
      - FileLoggingHandler:
          filename: "main.log"
          log_level: debug

  # Verbose logging for a specific app
  hvac_control:
    handlers:
      - StreamLoggingHandler:
          log_level: debug
          stream: "stdout"
      - FileLoggingHandler:
          filename: "hvac.log"
          log_level: trace

# Web API configuration (optional — defaults shown)
webapi:
  port: 8081
  address: 127.0.0.1
  auth_token: "your-web-token"
  graphql:
    enabled: true
    auth_required: true
  webhooks:
    enabled: true
    auth_required: true
  mcp:
    enabled: false # opt-in
    auth_required: true
    auth_token: "your-mcp-token"

# App-failure notifications (optional — defaults shown)
notifications:
  on_app_failed: true
  persistent_notification: true
  notify_service: null           # set to e.g. "notify.mobile_app_phone" to enable
  throttle: "15m"
```

## Command Line Options

```bash
domovoy run --config /path/to/config.yml
```

| Option.    | Description                           |
| ---------- | ------------------------------------- |
| `--config` | Path to configuration file (required) |

## Next Steps

- [Creating Your First App](first-app.md) - App development guide
- [Callbacks Guide](../guides/callbacks.md) - Scheduling and events
- [Hot Reload](../guides/hot-reload.md) - Development workflow
