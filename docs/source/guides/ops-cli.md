# Operations CLI (`domovoy status / logs / restart / reload`)

Domovoy provides a set of thin HTTP client subcommands for
inspecting and controlling a **running** Domovoy instance without hand-writing
GraphQL queries or reading raw log files.

## Prerequisites

A Domovoy instance must be running with its web API enabled (the default:
`webapi.graphql.enabled: true`). The `--follow` / `logs --follow` variant
additionally requires `webapi.log_stream.enabled: true`.

## Connection settings

All ops commands share the same connection flags:

| Flag      | Default (from `config.yml`) | Description                                     |
| --------- | --------------------------- | ----------------------------------------------- |
| `-c FILE` | `config.yml` in CWD         | Config file to auto-discover address/port/token |
| `--url`   | `http://127.0.0.1:8081`     | Override the base URL                           |
| `--token` | `webapi.auth_token` value   | Override the bearer token                       |

Resolution priority: CLI flags > `config.yml` > built-in defaults.
`auth_token` in `config.yml` can be a plain string or a `SecretRef` — the CLI
resolves vault-backed tokens automatically.

## `domovoy status`

```bash
domovoy status                           # uses config.yml in CWD
domovoy status -c /path/to/config.yml
domovoy status --url http://host:8081 --token mytoken
domovoy status --json                    # machine-readable JSON
```

Displays an engine summary (uptime, version, status from `/healthz`) followed
by an app table:

```text
Engine: ok  uptime=3600s  version=1.0.0  url=http://127.0.0.1:8081

APP        CLASS       STATUS    CALLBACKS  LAST_ERROR
heating    HeatingApp  RUNNING           3
lights     LightsApp   *FAILED           0  2026-07-03T10:00:00 initialize() crashed

* FAILED apps detected — exit code 1
```

**Exit codes:**

- `0` — all apps healthy (RUNNING or non-FAILED)
- `1` — one or more apps are in FAILED state
- `2` — could not reach the server (connection error, 401/403)

Exit code 1 is useful for systemd `ExecStartPost=` health checks or cron
monitoring.

## `domovoy logs`

```bash
domovoy logs                             # last 200 entries from ring buffer
domovoy logs --app heating               # filter to one app
domovoy logs --level ERROR               # minimum log level
domovoy logs -n 500                      # up to 500 entries
domovoy logs --contains "thermostat"     # substring filter (case-insensitive)
domovoy logs --json                      # JSON array output

# Combine filters:
domovoy logs -a heating -l ERROR -n 50 --contains "timeout"
```

Entries are printed oldest-first in the format:
`<timestamp>  <LEVEL>    [<app_name>]  <message>`

### `--follow` — live SSE stream

```bash
domovoy logs --follow                    # all apps, all levels
domovoy logs -a heating -l WARNING -f   # follow WARNING+ for heating only
```

`--follow` connects to `GET /logs/stream` (the log-streaming SSE endpoint). This
requires `webapi.log_stream.enabled: true` in `config.yml`. Press Ctrl-C to
stop. If the server responds with 404, the error message tells you which config
key to set.

**Supported level values:** `TRACE`, `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`

## `domovoy restart`

```bash
domovoy restart heating
domovoy restart heating --url http://host:8081 --token tok
```

Calls the `restartApp` GraphQL mutation — terminate the named app and re-run
`initialize()`. Does **not** re-import the module (use `domovoy reload` for
that). Exit 0 on success, 1 on failure, 2 on connection error.

## `domovoy reload`

```bash
domovoy reload heating                         # reload app by name
domovoy reload /apps/heating_apps.py --file    # reload by file path
```

Calls `reloadApp` or `reloadFile` (depending on `--file`) — re-imports the
module and restarts affected apps. Prints the structured reload outcome
including duration, which apps were restarted, and whether old code is still
running (in case the import failed).

## `domovoy callbacks`

```bash
domovoy callbacks heating
domovoy callbacks heating --json
```

Lists all callbacks registered by the named app: type, function name, times
called, last call/error timestamps, and any active listener filters.

## `domovoy explain`

```bash
domovoy explain heating
domovoy explain heating --json
```

Answers "what did my app actually register?" for a running app:

- **Schedules** with the trigger and the **next fire time** from the scheduler
- **Listeners** labelled by the entity ids / events they subscribe to, plus any
  active filters (`to=`, `for_=`, pending timers)
- **Webhooks** with their paths
- **ServEnt entities** the app created, with resolved entity ids
- Per-callback `times_called`, `last_call`, and `last_error` timestamps

Use it when a callback "isn't firing" — a typo like subscribing to
`binary_sensor.hall` instead of `binary_sensor.hallway` is visible at a glance.

```text
App: heating (HeatingApp, status=RUNNING)
Registered: 3 callback(s)
  [cron[hour='8', minute='0']] HeatingApp.on_schedule -> next 2026-07-04T08:00:00
    times_called=5  last_call=2026-07-03T08:00:00  last_error=none
  [sensor.temperature] HeatingApp.on_temp_change
    filter: to='on', for_=300s
    times_called=12  last_call=2026-07-03T15:30:00  last_error=none
  [webhook(sync)] HeatingApp.on_webhook
    times_called=0  last_call=never  last_error=none
Entities: 1
  [sensor] Temperature (sensor.heating_temperature)
```

The same information is logged at DEBUG as a compact block right after each
app's `initialize()` completes (and after every hot reload), so the startup log
answers the question too — see `domovoy/core/registration_summary.py`.

## Error handling

All commands produce clean, human-readable error messages:

- **Server down:** `Error: Cannot connect to Domovoy at http://…: <reason>`
- **401/403:** `Error: Authentication failed: invalid or missing auth token (try
  --token)`
- **GraphQL error:** `Error: GraphQL error: <message>`

No Python tracebacks are shown for expected failure modes.
