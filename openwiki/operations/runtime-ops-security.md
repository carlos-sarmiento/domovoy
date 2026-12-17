# Operations and Security

This page summarizes runtime operations and security concerns.

## Deployment basics

The README recommends Docker for running Domovoy and shows a `/config` volume
containing `config.yml` and `apps/` (`/README.md`, `/Dockerfile`). Local
development commonly uses `uv sync` and `domovoy run --config config.yml`
(`/CLAUDE.md`).

Minimum runtime facts from `/pyproject.toml`:

- Python `>=3.14.2`.
- CLI entrypoint: `domovoy`.
- Runtime dependencies include watchdog, APScheduler, websockets, aiohttp,
  Strawberry GraphQL, MCP, pyserde, cryptography, HTTPX, icalendar, aiomqtt, and
  Domovoy typing packages.

## Configuration operations

`config.yml` is the main configuration file. Required basics are `app_suffix`,
`app_path`, `timezone`, and `install_pip_dependencies`
(`/docs/source/getting-started/configuration.md`). The configuration model is
implemented as dataclasses in `/domovoy/core/configuration.py`.

Useful config-facing CLI commands:

```bash
# Print effective config with defaults and secrets redacted
domovoy config --config config.yml

# Offline validation
domovoy validate --config config.yml

# Environment/connectivity diagnostics
domovoy doctor --config config.yml

# Combined pre-start health check
domovoy check --config config.yml
```

Do not read or expose live secrets while documenting or debugging. Use `domovoy
config` or source-level inspection for redacted/default behavior.

## Web API surfaces

The aiohttp web server is constructed in
`/domovoy/core/services/webapi/__init__.py` when `webapi.server_enabled` is true
(`/domovoy/core/configuration.py`). Surfaces:

| Surface    | Route                             | Default / auth notes                                                                                                                                    |
| ---------- | --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Health     | `GET /healthz`                    | Always registered when the server runs; unauthenticated.                                                                                                |
| Metrics    | `GET /metrics`                    | Optional; unauthenticated when enabled.                                                                                                                 |
| GraphQL    | `/graphql`                        | Enabled by default in `GraphQLConfig`, but requires `webapi.auth_token` when auth is required. Query limits and introspection are controlled by config. |
| Webhooks   | `/apps/{app_name}/{webhook_path}` | Enabled by default in `WebhooksConfig`, requires a shared or webhook token unless per-webhook auth bypass applies.                                      |
| Log stream | `GET /logs/stream`                | Optional SSE; bearer or query token support for browser `EventSource`.                                                                                  |
| MCP        | `/mcp`                            | Optional; auth required by default, activation-gated tool disclosure by default, generic `fire_event` disabled by default.                              |
| Dashboard  | `/`                               | Optional static UI. The page itself is unauthenticated and contains no data; data/actions use GraphQL auth.                                             |

Deployment caution: if binding beyond localhost, put explicit thought into auth
tokens, reverse-proxy behavior, and unauthenticated `/healthz` and `/metrics`
exposure. Source comments intentionally make `/metrics` unauthenticated for
scraper convenience and `/healthz` unauthenticated for health checks
(`/domovoy/core/configuration.py`, `/domovoy/core/services/webapi/__init__.py`).

## Operations CLI

Ops commands are thin clients against a running Domovoy web API
(`/domovoy/cli.py`, `/domovoy/cli_ops.py`, `/docs/source/guides/ops-cli.md`):

```bash
domovoy status --config config.yml
domovoy logs --config config.yml -n 200
domovoy logs --config config.yml --follow
domovoy restart my_app --config config.yml
domovoy reload my_app --config config.yml
domovoy reload apps/my_apps.py --file --config config.yml
domovoy callbacks my_app --config config.yml
domovoy explain my_app --config config.yml
```

The ops commands share `--config`, `--url`, and `--token` options. GraphQL and
log-stream configuration determines which commands can reach the running
instance.

## Webhook tooling

`domovoy webhook fire` lets operators test webhooks without external systems
(`/domovoy/cli.py`). It supports method selection, JSON or text body, body
files, headers, query parameters, and optional HMAC-SHA256 signing with a plain
secret or `!secret key_name` lookup.

Use this alongside `/docs/source/guides/webhooks.md` and tests under `/tests/test_webhook_*.py`.

## Secrets vault

Domovoy has encrypted YAML secrets managed through `/domovoy/cli_secrets.py` and
runtime services under `/domovoy/core/services/secrets/`. The README documents
encrypt/decrypt basics and `SecretRef` usage. The engine loads a vault when
`secrets` config exists, binds `SecretRef`s to config/service objects, and
starts a watcher so rotations can apply without restarting
(`/domovoy/core/engine/engine.py`).

CLI commands:

```bash
domovoy secrets generate-key
domovoy secrets encrypt -f secrets.yml --password-file .vault_pass
domovoy secrets decrypt -f secrets.yml --password-file .vault_pass
domovoy secrets edit --config config.yml
```

Security cautions:

- Do not commit plaintext secrets or vault password files.
- Do not read `.env` or live secret-bearing files during agent work.
- Prefer `SecretRef` for tokens/API keys in config and app configs.
- `DOMOVOY_VAULT_KEY` and `DOMOVOY_VAULT_PASSWORD_FILE` environment variables
  can influence vault loading (`/domovoy/core/engine/engine.py`).

One documentation drift observed during discovery:
`/docs/source/getting-started/init.md` links to `../guides/secrets.md`, but no
such guide file was observed. Current reliable sources are README, CLI source,
secrets service source, and tests under `/tests/test_secrets_*.py`.

## Dry-run mode

Dry-run mode is designed for safer testing against real reads and subscriptions.
The startup banner in `/domovoy/app.py` states that service calls, `fire_event`,
ServEnt writes, outbound HTTP, and notifications are logged and skipped, while
reads/subscriptions are real. Use:

```bash
domovoy run --config config.yml --dry-run
domovoy run-app ./some_app.py --dry-run
```

Docs and tests: `/docs/source/guides/dry-run.md`, `/tests/test_dry_run.py`.

## Observability and reliability

Important operational features:

- startup summary (`/domovoy/core/startup_summary.py`);
- callback history (`/domovoy/core/callback_history.py`);
- reload history (`/domovoy/core/reload_history.py`);
- optional durable history persistence (`/domovoy/core/services/history/`);
- health device via ServEnts (`/domovoy/core/health_device.py`, `/docs/source/guides/health-device.md`);
- watchdog restart supervisor (`/domovoy/core/watchdog.py`, `/docs/source/guides/watchdog.md`);
- app-failure notifications and optional error digest (`/domovoy/core/failure_notifications.py`);
- GraphQL logs/reloads/entities/callbacks and optional SSE log stream;
- Prometheus-style metrics at `/metrics` when enabled.

Tests: `/tests/test_health_device.py`, `/tests/test_watchdog.py`,
`/tests/test_watchdog_engine.py`, `/tests/test_metrics_endpoint.py`,
`/tests/test_log_stream.py`, `/tests/test_error_digest.py`,
`/tests/test_callback_history.py`, `/tests/test_reload_history.py`.

## Backup and restore

Backup/restore commands are in `/domovoy/cli.py` and `/domovoy/cli_backup.py`;
user docs are in `/docs/source/guides/backup-restore.md`.

```bash
domovoy backup --config config.yml --out domovoy-backup.tar.gz
domovoy restore domovoy-backup.tar.gz --dir ./restore-target --dry-run
domovoy restore domovoy-backup.tar.gz --dir ./restore-target --force
```

The backup command is intended for offline operational state such as config,
encrypted secrets, and storage DB. Be careful not to add plaintext secrets or
password files to backup output.

## Shell / async console

`domovoy shell` attaches an async Python REPL to a running engine through a UNIX
socket (`/domovoy/shell_client.py`, `/domovoy/core/services/shell/`,
`/docs/source/guides/shell.md`). It is powerful and dangerous: the shell
executes arbitrary Python in the engine process. It is socket-only, not TCP, but
socket filesystem permissions and host access still matter.

Enable only for trusted operators and local debugging. Tests: `/tests/test_shell.py`.

## MCP and agent access

The MCP endpoint is optional and off by default (`McpConfig.enabled = False`).
Safety-oriented defaults in `/domovoy/core/configuration.py` include:

- `auth_required=True`;
- `require_activation=True` for progressive tool disclosure;
- `enable_fire_event=False` for the generic HA event tool.

App-specific actions should be explicitly exposed through
`meta.expose_mcp_action(...)`; generic fire-event access should remain an
intentional deployment decision. Tests under `/tests/test_mcp_*.py` cover MCP
behavior.
