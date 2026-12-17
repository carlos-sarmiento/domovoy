# Domovoy Health Device

Domovoy registers a built-in internal app (`domovoy_health`) that
creates a **Domovoy Health** device in Home Assistant with seven diagnostic
sensors reflecting engine state in real time.

## Why This Matters

App count, callback count, last-reload outcome, and engine uptime are all
information you previously had to build yourself (see `apps/stats_apps.py` for
the hand-rolled pattern). The built-in health device gives you this out of the
box in every Domovoy installation, without writing a single line of app code.

These entities are designed for:

- **HA dashboards** — surface engine health alongside your automations.
- **HA automations** — trigger on the `binary_sensor.domovoy_healthy` problem
  sensor, complement the `domovoy_app_failed` failure notifications.
- **Monitoring** — feed Grafana, Uptime Kuma, or any HA-integrated tool.

## Entities

All entities belong to a single **Domovoy Health** device with
`entity_category: diagnostic`.

| Entity ID                       | Kind          | Description                                               |
| ------------------------------- | ------------- | --------------------------------------------------------- |
| `sensor.domovoy_apps_running`   | sensor        | Count of RUNNING user apps (health app excluded)          |
| `sensor.domovoy_apps_failed`    | sensor        | Count of FAILED apps; attributes list failed names        |
| `binary_sensor.domovoy_healthy` | binary_sensor | PROBLEM class: ON means one or more apps are failed       |
| `sensor.domovoy_callback_count` | sensor        | Total active callbacks across all user apps               |
| `sensor.domovoy_uptime`         | sensor        | Engine uptime in seconds (monotonic, `total_increasing`)  |
| `sensor.domovoy_last_reload`    | sensor        | Summary line of the most recent hot-reload (or `unknown`) |
| `sensor.domovoy_version`        | sensor        | Installed `domovoy` package version string                |

### `binary_sensor.domovoy_healthy` — PROBLEM class

The `binary_sensor` uses the `problem` device class: `ON` means a problem
exists (one or more apps are FAILED). This follows the HA convention where a
PROBLEM-class binary sensor is ON when bad.

Use it in HA automations alongside `domovoy_app_failed` events for
two independent alerting paths.

### `sensor.domovoy_apps_failed` attributes

When apps are FAILED, the sensor state is the count and the `failed_app_names`
attribute lists them:

```yaml
state: 2
attributes:
  failed_app_names:
    - heating_app
    - garden_lights_app
```

When zero apps are failed the attribute is absent (empty dict).

## Update Strategy

The device uses a dual-update model:

1. **Periodic fallback**: a `run_every` timer (default 60 s) refreshes all
   sensors on a fixed schedule.
2. **Push on lifecycle events**: the engine calls `schedule_update()` immediately
   after every hot-reload event and every app-failure transition, so the device
   reflects reality without waiting for the timer.

## Configuration

The health device is enabled by default. Add an optional `health_device` block
to `config.yml` to customise it:

```yaml
health_device:
  enabled: true                 # default; set false to disable entirely
  device_name: "Domovoy"        # default; HA device display name
  update_interval_seconds: 60   # default; periodic refresh interval (>= 1)
```

### Options

| Key                       | Type   | Default     | Description                                 |
| ------------------------- | ------ | ----------- | ------------------------------------------- |
| `enabled`                 | bool   | `true`      | Set `false` to skip registration entirely.  |
| `device_name`             | string | `"Domovoy"` | Display name of the HA device.              |
| `update_interval_seconds` | int    | `60`        | Periodic sensor refresh rate. Must be >= 1. |

### Disabling

```yaml
health_device:
  enabled: false
```

When disabled, no HA entities are created and the internal app is never started.

## Prerequisites

- **Home Assistant must be configured** (`hass_url` + `hass_access_token`). The
  health device creates HA entities via the ServEnts HA component; without HA
  there is nothing to write to.
- **ServEnts component**: the standard Domovoy + ServEnts HA integration. If the
  component is absent, `initialize()` fails, the health app enters FAILED state
  with a clear log message, and all user apps continue normally.

## Tolerance

- **HA down during updates**: `set_to()` failures are caught and logged as
  WARNING. The health app never crashes and never propagates errors to the engine
  or to user apps.
- **ServEnts absent**: if `create_sensor` / `create_binary_sensor` fail during
  `initialize()`, the health app enters FAILED state. The engine and all user
  apps are unaffected.
- **Engine shutting down**: entities use `auto_unavailable=False` so a clean
  Domovoy shutdown does not mark them as unavailable in HA — they retain their
  last known value.

## Example HA Automation

```yaml
automation:
  - alias: "Alert when Domovoy apps fail"
    trigger:
      - platform: state
        entity_id: binary_sensor.domovoy_healthy
        to: "on"
    action:
      - service: notify.mobile_app_phone
        data:
          title: "Domovoy: apps failing"
          message: >
            {{ state_attr('sensor.domovoy_apps_failed', 'failed_app_names') | join(', ') }}
```
