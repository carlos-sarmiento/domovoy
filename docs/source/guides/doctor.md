# Running `domovoy doctor`

`domovoy doctor` is the **online diagnostics** command. It runs every offline
check that `domovoy validate` does, plus live network checks — Home Assistant
WebSocket reachability and authentication, port bindability, and vault
decryption. Use it whenever you set up a new deployment or want a single command
that tells you exactly what is wrong with your environment.

## Usage

```bash
# Run all checks using config.yml in the current directory
domovoy doctor

# Point at a specific config
domovoy doctor -c /path/to/config.yml

# Skip config parsing; run only checks that do not require a config
domovoy doctor --no-config

# Increase HA connection timeout (default: 5 seconds)
domovoy doctor -c config.yml --timeout 10

# Machine-readable JSON output
domovoy doctor --json
```

## What it checks

Each check runs independently — a failure in one check never prevents the rest
from running.

| Check             | Code              | Description                                                                       |
| ----------------- | ----------------- | --------------------------------------------------------------------------------- |
| Config parse      | `config`          | Parses `config.yml` via the same renderer as `domovoy run` (line/field-precise).  |
| Timezone          | `timezone`        | `config.timezone` is a valid IANA/pytz timezone string.                           |
| App path          | `app_path`        | `config.app_path` directory exists and contains `*{app_suffix}.py` files.         |
| HA reachability   | `ha_reachability` | TCP connection + WebSocket handshake to `hass_url`. Reports HA version on PASS.   |
| HA auth           | `ha_auth`         | Token accepted by HA. Clearly separated from reachability (different root cause). |
| ServEnts presence | `servents`        | Whether the ServEnts custom component is registered in HA (WARN when absent).     |
| Vault             | `vault`           | Decrypts the secrets vault with the resolved key. Tests the actual key/password.  |
| Port              | `port`            | Tries to bind the configured `webapi.address:port` and immediately releases it.   |
| MCP token         | `mcp_token`       | When MCP is enabled and auth required, checks that `auth_token` is configured.    |
| App files         | `app_files`       | Imports every `*{app_suffix}.py` in collect-only mode; reports errors and counts. |

Checks with `SKIP` status were not applicable (e.g. `ha_reachability` when
`hass_url` is not configured). SKIP never causes a non-zero exit code.

## Exit codes

- `0` — all checks are PASS, WARN, or SKIP (no failures).
- `1` — one or more checks are FAIL.

## Human-readable output

```text
[PASS] config: Config 'config.yml' parsed successfully
[PASS] timezone: Timezone 'America/New_York' is valid
[PASS] app_path: app_path '/srv/domovoy/apps' found with 3 app file(s)
[PASS] ha_reachability: HA WebSocket reachable at 'ws://homeassistant.local:8123/api/websocket' (HA 2024.1.0)
[PASS] ha_auth: Home Assistant token accepted
[WARN] servents: ServEnts integration not found in Home Assistant
       Install the ServEnts custom component in HA for entity creation support.
       Without it, servents.create_*() calls will fail at runtime.
[SKIP] vault: Vault check skipped (no secrets configured)
[PASS] port: Web API port 127.0.0.1:8081 is available
[SKIP] mcp_token: MCP token check skipped (MCP is not enabled)
[PASS] app_files: App file check: 3 file(s) imported, 5 app(s) registered: hall_motion, ...

Doctor summary: 6 passed, 1 warned, 0 failed, 2 skipped.
All checks passed.
```

## JSON output

`--json` emits a stable machine-readable shape for CI or tooling:

```json
{
  "ok": true,
  "files_checked": 3,
  "app_names": ["hall_motion", "porch_light", "sunrise_alert", "pool_pump", "dashboard"],
  "checks": [
    {
      "code": "ha_reachability",
      "status": "pass",
      "message": "HA WebSocket reachable at 'ws://homeassistant.local:8123/api/websocket' (HA 2024.1.0)",
      "hint": null
    },
    {
      "code": "ha_auth",
      "status": "fail",
      "message": "Home Assistant rejected the access token",
      "hint": "Check that hass_access_token in config.yml is a valid long-lived access token. Generate one in HA under Profile → Long-Lived Access Tokens."
    }
  ]
}
```

Stable check `code`s: `config`, `timezone`, `app_path`, `ha_reachability`,
`ha_auth`, `servents`, `vault`, `port`, `mcp_token`, `app_files`.

## Distinguishing unreachable HA from bad token

`doctor` deliberately separates the HA checks into two independent findings:

- `ha_reachability` — can we reach the host at all (TCP / WebSocket connect)?
- `ha_auth` — did HA accept the token?

If the host is unreachable, `ha_auth` and `servents` are reported as `SKIP` so
you know the token was never tested. If the host is reachable but the token is
rejected, `ha_reachability` is `PASS` and `ha_auth` is `FAIL` with an
actionable hint.

## HA connectivity timeout

The default timeout for the HA WebSocket connect and auth handshake is
**5 seconds**. If your HA instance is on a slow network, increase it:

```bash
domovoy doctor -c config.yml --timeout 15
```

## Pre-start gate in scripts

```bash
#!/bin/bash
set -e
domovoy doctor -c /config/config.yml || exit 1
exec domovoy run -c /config/config.yml
```

This ensures `doctor` passes before the engine starts. The `--json` flag is
useful if you want to parse the exit reason in CI:

```bash
output=$(domovoy doctor --json)
if ! echo "$output" | python3 -c "import sys, json; sys.exit(0 if json.load(sys.stdin)['ok'] else 1)"; then
  echo "$output" | python3 -m json.tool
  exit 1
fi
```
