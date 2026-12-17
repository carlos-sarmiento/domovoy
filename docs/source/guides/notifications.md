# App-Failure Notifications

When an app enters FAILED status — at startup, after a hot reload,
or from a crashed `initialize()` — Domovoy can push a notification directly
into Home Assistant without polling.

## Why This Matters

Failures are logged and visible via GraphQL/MCP, but logs require you to _go
looking_. With failure notifications enabled, a crashed app at 11 pm shows up
as a persistent notification in your HA UI (or on your phone) immediately —
before you discover cold radiators in the morning.

## How It Works

When an app transitions to FAILED, the engine (not the dead app) calls three HA
services in sequence:

1. **`persistent_notification.create`** — always pushed unless
   `persistent_notification: false`. Creates a durable notification in the HA
   sidebar with the app name, failure phase, error summary, and timestamp.
2. **`notify.<service>`** — optional mobile/email push. Set `notify_service` to
   the HA service you use, e.g. `notify.mobile_app_pixel`.
3. **`domovoy_app_failed` event** — always fired (when HA is connected). Lets
   you build your own HA automations on top of failure signals without relying
   on Domovoy's own delivery.

All three calls are HA-down-tolerant: if HA is disconnected or a service call
fails, a warning is logged and the failure path continues uninterrupted. The
reload pipeline is never delayed.

### Reload Regressions

A _reload regression_ is when a hot reload takes an app from RUNNING to FAILED
(e.g. a syntax error in a saved file). These are also notified via the same
channel, with `phase: reload` in the event data.

Regression notifications respect the same throttle and enable flag as startup
failures.

## Configuration

Add a `notifications` section to `config.yml`:

```yaml
notifications:
  on_app_failed: true          # default; false disables all delivery
  persistent_notification: true # default; false skips persistent_notification.create
  notify_service: null          # optional: "domain.service", e.g. "notify.mobile_app_phone"
  throttle: "15m"               # default; per-(app, phase) suppress window
```

### Options

| Key                       | Type   | Default | Description                                                             |
| ------------------------- | ------ | ------- | ----------------------------------------------------------------------- |
| `on_app_failed`           | bool   | `true`  | Master enable/disable switch.                                           |
| `persistent_notification` | bool   | `true`  | Create a HA `persistent_notification` on failure.                       |
| `notify_service`          | string | `null`  | HA service in `domain.service` format (e.g. `notify.mobile_app_pixel`). |
| `throttle`                | string | `"15m"` | Per-(app, phase) suppress window. Accepts `s`, `m`, `h`, `d` units.     |

### Throttle

The throttle window suppresses repeated notifications for the same (app, phase)
pair within the configured duration. This prevents reload-loop spam: if an app
crashes repeatedly during development, you get one notification per 15-minute
window (by default), not one per reload.

The throttle is keyed by **both** app name and phase, so a `initialize`
failure and a `reload` failure for the same app both push (they are considered
distinct incidents).

Throttle examples:

```yaml
throttle: "15m"  # 15 minutes (default)
throttle: "1h"   # 1 hour
throttle: "30s"  # 30 seconds (useful for testing)
throttle: "0s"   # always notify (disables throttling)
```

## HA Event: `domovoy_app_failed`

Every failure (throttle check passes) fires this HA event regardless of
`persistent_notification` or `notify_service` settings:

```json
{
  "app_name": "heating_app",
  "phase": "initialize",
  "error_summary": "RuntimeError: sensor not found",
  "timestamp": "2026-07-02T23:15:42.000000+00:00"
}
```

| Field           | Description                                           |
| --------------- | ----------------------------------------------------- |
| `app_name`      | The short app name as registered with `register_app`. |
| `phase`         | `initialize` or `reload`.                             |
| `error_summary` | First line of the exception, or `null`.               |
| `timestamp`     | ISO 8601 UTC timestamp of the failure.                |

### Example HA Automation

```yaml
automation:
  - alias: "Alert on Domovoy app failure"
    trigger:
      platform: event
      event_type: domovoy_app_failed
    action:
      - service: notify.mobile_app_phone
        data:
          title: "Domovoy: {{ trigger.event.data.app_name }} failed"
          message: >
            Phase: {{ trigger.event.data.phase }}
            Error: {{ trigger.event.data.error_summary }}
```

## Behavior When HA Is Down

- **HA not configured** (`hass_url`/`hass_access_token` absent): a WARNING is
  logged and no service call is attempted. The feature is silently no-op.
- **HA configured but disconnected**: a WARNING is logged and delivery is
  skipped. The throttle is still updated, so a reconnect after the window
  re-enables delivery.
- **Service call fails**: the error is logged at WARNING and the next step runs
  (e.g. `fire_event` still runs even if `persistent_notification` failed).

## Disabling Notifications

Set `on_app_failed: false` to disable all delivery globally:

```yaml
notifications:
  on_app_failed: false
```

To keep the `domovoy_app_failed` event but skip HA notifications:

```yaml
notifications:
  persistent_notification: false
  notify_service: null
```

The event is fired regardless of `persistent_notification` and `notify_service`
as long as `on_app_failed: true` and HA is connected.

## Daily Error Digest

Instead of a push for every callback exception in a flapping app, the daily
error digest sends **one summary per day**: which apps logged ERROR+ messages
in the lookback window, how many times, and a sample of the most recent
message per app. Days with no errors send nothing.

The digest reuses the same grouping logic as the MCP
`get_recent_errors_summary` tool and delivers through the same channels as
app-failure notifications: `persistent_notification.create` plus the optional
`notify_service` configured above.

### Error digest configuration

The digest is **opt-in, disabled by default**. Enable it with an
`error_digest` block inside the `notifications` section:

```yaml
notifications:
  notify_service: notify.mobile_app_pixel # shared with failure notifications
  error_digest:
    enabled: true        # default false; true schedules the daily digest
    time: "09:00"        # HH:MM (UTC) time of day to send
    min_level: ERROR     # minimum log level scanned (e.g. WARNING, ERROR, CRITICAL)
    lookback_hours: 24   # how far back to scan the log ring buffer
```

| Key              | Type   | Default   | Description                                     |
| ---------------- | ------ | --------- | ----------------------------------------------- |
| `enabled`        | bool   | `false`   | Opt-in switch; nothing is scheduled when false. |
| `time`           | string | `"09:00"` | Time of day (HH:MM, UTC) the digest is sent.    |
| `min_level`      | string | `"ERROR"` | Minimum log level included in the scan.         |
| `lookback_hours` | int    | `24`      | Window scanned backwards from the digest time.  |

Config validation rejects malformed `time` values (must be `HH:MM` with
`00 <= HH < 24` and `00 <= MM < 60`), unknown `min_level` names, and
`lookback_hours < 1`.

### What The Digest Contains

Errors are read from the in-memory log ring buffer (the same buffer behind
GraphQL `logs` and MCP `get_logs`), grouped per app:

- **error count** in the window
- **first and last occurrence** timestamps
- a **sample message** (the most recent error, truncated to 200 chars)

Log entries with no app attribution (engine-level errors) are grouped under
`__engine__`.

```text
# Daily Error Summary

## heating: 14 error(s)
Sample: RuntimeError: thermostat sensor not found

## weather_poll: 3 error(s)
Sample: HttpRequestError: 503 from api.open-meteo.com
```

### Behavior Notes

- **Empty days are silent.** If nothing at `min_level`+ was logged in the
  window, no notification is created.
- **HA-down tolerant.** If HA is not configured or disconnected at digest
  time, the digest is logged and delivery is skipped — never an exception.
- **Ring buffer bounds apply.** The digest scans the in-memory ring buffer
  (default 5000 entries), so on very chatty systems the effective window may
  be shorter than `lookback_hours`. Persistent history is covered by history persistence.
- The digest does not fire the `domovoy_app_failed` event — that event is
  reserved for real-time failure transitions.
