---
argument-hint: DOMOVOY_URL
description:
  Query a running domovoy instance using the domovoy CLI. Status, logs, app
  details, and control commands with human-friendly output. GraphQL available
  as an escape hatch.
metadata:
  author: Carlos
  version: "2.0.0"
  when:
    "When user wants to query a running domovoy instance, check app status, read
    logs, list callbacks, inspect app details, or control the engine"
  examples:
    - "List all running apps on http://myhost:8081"
    - "Show logs for my_app"
    - "Check callback history for my_app"
    - "What did my_app register?"
    - "Restart my_app"
    - "Get error logs"
    - "Is my app running?"
  keywords:
    - domovoy
    - cli
    - graphql
    - api
    - query
    - logs
    - status
    - shutdown
name: domovoy-cli
---

# Skill: Domovoy CLI Client

Use this skill to run and inspect Domovoy through the CLI.

## When to Use

Use this skill when interacting with a **running** domovoy instance. Covers
querying app status, reading logs, inspecting callbacks, and controlling apps.

**This skill delegates to the `domovoy` CLI commands** — which are the
human-friendly interfaces to the web API. GraphQL and MCP tools are available
as advanced escape hatches, but the CLI covers most use cases.

## Quick Commands

All commands connect to a running Domovoy instance (default
`http://127.0.0.1:8081`; override with `--url` or configure in `config.yml`).

### Check Status

```bash
# Show all apps with their status, callback count, and any failures
domovoy status

# As JSON for scripting
domovoy status --json

# Exit code 0 if all healthy, 1 if any app is FAILED
echo $?
```

### Query Logs

```bash
# Show recent logs (newest first)
domovoy logs

# Filter to one app
domovoy logs --app my_app

# Minimum log level (default: all levels)
domovoy logs --level ERROR

# Last 500 entries
domovoy logs -n 500

# Substring filter (client-side)
domovoy logs --contains "thermostat"

# Live tail (requires webapi.log_stream.enabled: true)
domovoy logs --follow

# Combine filters
domovoy logs -a heating -l ERROR -f
```

### Callback Details

```bash
# List all callbacks for an app
domovoy callbacks my_app

# Show invocation history, last call, last error
domovoy callbacks my_app --json
```

### Explain an App

```bash
# Show what the app registered: listeners, schedules (next fire), webhooks, entities
domovoy explain my_app

# JSON output
domovoy explain my_app --json
```

### Control Apps

```bash
# Restart an app (re-run initialize(); does NOT re-import the module)
domovoy restart my_app

# Hot-reload an app (re-imports the module)
domovoy reload my_app

# Reload by file path
domovoy reload /path/to/my_app_apps.py --file
```

### Shutdown

```bash
# Gracefully shut down the engine
domovoy shutdown
```

## Configuration

Connection defaults are read from `config.yml` (`webapi` section):

```yaml
webapi:
  address: 127.0.0.1
  port: 8081
  auth_token: your-bearer-token # required by default
```

Override with CLI flags:

```bash
domovoy status --url http://10.0.0.5:8081 --token mytoken
```

## Authentication

Most endpoints require bearer authentication by default. Provide the token via:

- `webapi.auth_token` in `config.yml` (auto-discovered)
- `--token` CLI flag
- Environment variable (check `domovoy status --help`)

Authentication is disabled for `/healthz` (health check) and optionally for
`/logs/stream` (live log tail) if configured otherwise.

## GraphQL Escape Hatch

For advanced queries not covered by CLI commands, use the GraphQL endpoint
directly at `http://host:8081/graphql`. The CLI commands internally use GraphQL
queries; for rare cases requiring custom fields or complex filters, you can
hand-write GraphQL queries using `curl`:

```bash
curl -X POST 'http://localhost:8081/graphql' \
  -H 'Authorization: Bearer your-token' \
  -H 'Content-Type: application/json' \
  -d '{
    "query": "{ applications { appName status } }"
  }' | jq
```

Query the actual GraphQL schema by running `domovoy status --help` for
connection examples, or read the docs at
`docs/source/guides/web-api.md` (the GraphQL section lists all queries and
mutations).

## MCP Server

Domovoy also exposes its engine as an MCP (Model Context Protocol) server (when
enabled). MCP tools include `get_logs`, `list_apps`, `restart_app`, `reload`,
and `invoke_app_action` for agent automation.

## When to Use GraphQL vs CLI

| Task                              | Use CLI               | Use GraphQL/MCP |
| --------------------------------- | --------------------- | --------------- |
| Show app status                   | ✓ `domovoy status`    |                 |
| Read logs                         | ✓ `domovoy logs`      |                 |
| List callbacks                    | ✓ `domovoy callbacks` |                 |
| Restart/reload an app             | ✓ `domovoy restart`   |                 |
| Explain what an app registered    | ✓ `domovoy explain`   |                 |
| Custom queries / programmatic API |                       | ✓ GraphQL / MCP |
| Agent automation                  |                       | ✓ MCP           |

The CLI covers 95% of operational needs; GraphQL/MCP are there for the
remaining 5%.
