# Dry-Run Mode

`domovoy run --dry-run` starts the engine with **real reads and subscriptions
but suppressed writes**. It is the safest way to test a config or a new app
against a live Home Assistant without accidentally flipping lights, sending
notifications, or mutating any external state.

## What is and is not affected

| Operation                                                                   | Dry-run behaviour                          |
| --------------------------------------------------------------------------- | ------------------------------------------ |
| HA state reads (`get_state`, `get_full_state`, `get_all_entities`)          | Real - unchanged                           |
| HA subscriptions (`listen_state`, `listen_event`, `listen_trigger`)         | Real - callbacks fire                      |
| `hass.call_service(...)`                                                    | Logged at INFO, skipped (returns `None`)   |
| `hass.fire_event(...)`                                                      | Logged at INFO, skipped                    |
| ServEnt `create_*` / `set_to` / `report` (all route through `call_service`) | Logged and skipped                         |
| Outbound HTTP non-GET requests (`POST`, `PUT`, `PATCH`, `DELETE`)           | Logged at INFO, returns synthetic HTTP 200 |
| Outbound HTTP GET requests                                                  | Real - reads are allowed                   |
| `notify.send(...)`                                                          | Logged at INFO, skipped                    |
| Local SQLite storage reads and writes                                       | Real - local writes are safe               |
| Webhook listeners and callbacks                                             | Real - listening still works               |
| Scheduled callbacks (`run_daily`, `run_every`, etc.)                        | Real - fire as scheduled                   |

The guiding principle is: **reads and subscriptions are real; outbound mutations
are logged-and-skipped**.

## Usage

```bash
# Run against your normal config, but suppress all writes
domovoy run --config config.yml --dry-run
```

At startup the engine prints a banner:

```text
================================================================================
  DRY-RUN MODE ACTIVE
  Reads and subscriptions are REAL.
  Service calls, fire_event, ServEnt writes, and outbound
  HTTP/notify sends are LOGGED AND SKIPPED (no mutations).
================================================================================
```

Each suppressed write is logged at `INFO` level with a `DRY-RUN:` prefix so you
can follow exactly what _would_ have happened.

## Observing dry-run state

The sections below describe how to inspect dry-run behavior.

### /healthz

`GET /healthz` includes a `dry_run` field:

```json
{
  "status": "ok",
  "dry_run": true
}
```

### GraphQL

```graphql
query {
  dryRun
}
```

Returns `true` when the engine is running in dry-run mode.

## Notes

- Dry-run is a CLI-only flag; there is no `dry_run: true` in `config.yml` (the
  flag is intentional friction to avoid accidental production dry-runs).
- Local `storage` plugin writes (SQLite) are **not** suppressed because they are
  local-only and have no external side effects. If you need to keep storage clean
  across tests, use a separate `storage.database_path`.
- `call_service` always returns `None` in dry-run mode; apps that branch on the
  return value should handle `None` gracefully (they should anyway since the
  real API can also return `None`).
