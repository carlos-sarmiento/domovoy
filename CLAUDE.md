# CLAUDE.md

Domovoy is an async-first Python automation framework for Home Assistant (HA):
apps are typed Python classes instead of YAML/Node-RED. HA is optional — without
`hass_url`/`hass_access_token` it runs standalone (webhooks, MQTT, HTTP, etc.).

## Where to look

- Start with [openwiki/quickstart.md](openwiki/quickstart.md), then the linked
  architecture, workflow, operations, and testing notes.
- Per-feature user docs: `docs/source/guides/<topic>.md` (plugin quick reference
  in `guides/index.md`); config reference:
  `docs/source/getting-started/configuration.md`; API: `docs/source/api/`.
- Source-to-test map: `openwiki/testing-and-change-guide.md`.
- Agent playbooks: `skills/` (new app, add callback/mixin, CLI, debug, review).
- Document new features in `docs/source/guides/`, not here. Add only
  non-obvious invariants to "Change hazards" below.

## Development commands

```bash
uv sync                    # install
uv run pytest -q           # tests
uv run ruff check .        # lint
uv run ruff format .       # format
uv run pyright             # type check
uv sync --group docs && uv run --group docs sphinx-build -b html docs/source docs/build/html
scripts/dev.sh             # sandbox config + hello app (idempotent)
```

CLI (`domovoy/cli.py` wires argparse; logic lives in `cli_*.py` / `core/`):

| Command                                                            | Purpose                                         | Implementation                         |
| ------------------------------------------------------------------ | ----------------------------------------------- | -------------------------------------- |
| `run -c config.yml [--dry-run]`                                    | Start engine; dry-run skips writes, keeps reads | `domovoy/app.py`, `core/engine/`       |
| `run-app FILE [--hass-url/--hass-token]`                           | Run one app file with a synthesized config      | `cli.py`                               |
| `init [dir] [--defaults]`                                          | Scaffold a project                              | `cli_init.py`                          |
| `new-app NAME [--template ...\|--from-example X]`                  | Scaffold an app                                 | `cli_new_app.py`                       |
| `stubs [--out]`                                                    | Generate entity/service `.pyi` stubs from HA    | `cli_stubs.py`, `plugins/hass/typing/` |
| `validate`                                                         | Offline config + app import check               | `core/validate.py`, `core/collect.py`  |
| `doctor`                                                           | `validate` + live connectivity checks           | `core/doctor.py`                       |
| `check`                                                            | `validate` then `doctor`                        | `_handle_check` in `cli.py`            |
| `shell`                                                            | REPL attached to a running engine (UNIX socket) | `core/services/shell/`, `shell_client` |
| `status`, `logs [-f]`, `restart`, `reload`, `callbacks`, `explain` | Ops clients for a running instance's web API    | `cli_ops.py`                           |
| `secrets generate-key\|encrypt\|decrypt\|edit`                     | Encrypted vault management                      | `cli_secrets.py`                       |
| `backup`, `restore`                                                | Config/secrets/DB archive with manifest         | `cli_backup.py`                        |

`validate`/`doctor`/`check`/`status` exit 1 on failure; most support `--json`.

Live-server scripts: `scripts/mcp_smoke_test.py` (run engine with
`config.mcp-test.yml`, port 8765) and `scripts/mcp_logs_parity_test.py` (with
`config.mcp-test-trace.yml`).

## Architecture

- `AppEngine` (`domovoy/core/engine/engine.py`) owns app lifecycle and all
  engine services: `HassCore`, `CallbackRegister`, `EventListener`, web API,
  `HttpCore`, `MqttCore`, `NotifyCore`, `StorageCore`, secrets vault, watchdog,
  history persistence, shell.
- App lifecycle (`core/app_infra.py`): CREATED → INITIALIZING → RUNNING →
  FINALIZING → TERMINATED, or FAILED if `initialize()` raises.
- Hot reload: `core/dependency_tracking/` watches `app_path`, tracks imports
  (importlab), deep-reloads modules, and restarts affected apps.
- Web API (`core/services/webapi/`, aiohttp, default `127.0.0.1:8081`):
  GraphQL, webhooks `/apps/{app}/{path}`, MCP `/mcp`, SSE `/logs/stream`,
  dashboard `/`, `/healthz`, `/metrics`. Each part toggles independently.
- Apps subclass `AppBase[TConfig]` (`TConfig` is a `@dataclass` of
  `AppConfigBase`), implement `initialize()`/`finalize()`, and call
  `register_app(app_class=..., app_name=..., config=...)` from a
  `*{app_suffix}.py` file (default `_apps.py`).
- Plugins injected per app (`domovoy/plugins/<name>/`): `hass`, `callbacks`,
  `servents`, `http`, `notify`, `llm`, `mqtt`, `storage`, `tasks`, `apps`,
  `conditions`, `meta`, `log`, `utils`, `time`. Decorator API:
  `domovoy/applications/decorators.py`. Reusable apps: `domovoy/library/`.
  Recipes: `domovoy/recipes/`, `domovoy/integrations/`.
- Entity IDs are typed objects (`self.hass.entities.light.x`), not strings.
  Callbacks use flexible signatures: declare only the parameters you need.
- Testing harness: `domovoy/testing/` (`TestHarness` with fake HA, fake clock,
  service-call assertions).

## Code style

- ruff (rules in `pyproject.toml`), pyright, Python >=3.14.2, 120-char lines.
- Docstrings not required (D100–D107 ignored).
- Add dependencies to `pyproject.toml` `dependencies`.
- Examples: `examples/*_apps.py` is the source of truth. Docs include them via
  MyST `literalinclude`; `pyproject.toml` maps them into
  `domovoy/example_gallery/` for wheels; `tests/test_examples.py` validates them.

## Change hazards

These invariants are not obvious from a single file. Preserve them.

### Apps and callbacks

- Every callback runs through `AppWrapper.instrument_app_callback` (RUNNING
  guard, stats, invocation history). New listener kinds must register through
  `CallbackRegister` and a `*CallbackRegistration` on `AppWrapper` (see the
  MQTT path) so cancel, reload cleanup, GraphQL, MCP, `explain`, and metrics
  work without special cases.
- Filtered, rate-suppressed, or `when=`-guarded skips do not increment
  `times_called`; they record a `skipped_filtered` history entry.
- The scheduler runs with `misfire_grace_time=None` and never passes
  `next_run_time=None` to `add_job` (that adds the job paused). APScheduler's
  own logger is muted, so scheduler-side skips must be surfaced through
  `scheduler_event_logger`.
- `core/collect.py` collect-only mode makes `register_app()` record instead of
  scheduling. `validate`, the testing harness, and dry-run depend on it.
- Dry-run suppresses all writes (service calls, events, ServEnt updates, HTTP,
  notify, MQTT publish) but keeps reads and subscriptions.
- Apps must not call `asyncio.create_task()`; use `self.tasks` (auto-cancelled
  on termination). `initialize()` must be idempotent (reloads re-run it).

### Engine lifecycle

- `__terminate_app_unlocked` (shared by FAILED and TERMINATED) marks the app's
  ServEnt entities unavailable before `__clear_app_instance`. It uses the
  engine's own `HassCore`, skips opted-out entities, and swallows HA errors.
  Engine shutdown passes `mark_entities_unavailable=False`.
- Hot reload: `DependencyTracker.process_file_changed` captures app statuses
  before termination to detect RUNNING → FAILED regressions. Reload-on-demand
  (GraphQL, MCP, CLI) must use the same cascade. `restart_app` re-runs
  `initialize()` only; `reload` re-imports modules. `register_app()` during an
  import only schedules the start (`schedule_app_registration`); the cascade
  awaits `wait_for_pending_registrations` before reading post-reload statuses.
- Watchdog (`core/watchdog.py`): `record_reload_event` calls
  `on_reload_event`, `__reload_app` calls `on_manual_restart`, and a
  `restart_in_progress` guard stops the FAILED hook from double counting the
  watchdog's own restart. Backoff resets only after `stability_window_seconds`.
  `domovoy_health` is always excluded.
- Loop monitor (`core/loop_monitor.py`): the watcher thread only
  reads frames; it must not log or call app code, since log handlers belong to
  the loop thread. Reports run on the loop from the heartbeat. Stalls are
  attributed only when every sample agrees, so a busy loop is never blamed on
  one app.
- Failure notifications and the error digest are HA-down tolerant and never
  raise. Config key `notifications` is app-failure alerts;
  `notify` is the push-channel plugin.

### Web API

- The dashboard route is registered last in `build_webapi_application`. `/`,
  `/static/*`, `/healthz`, `/metrics` and `/.well-known/openapi.json` are
  unauthenticated and must never expose sensitive data; dashboard data flows
  only through `/graphql`. Every new API route needs an entry in
  `webapi/openapi.py` `OPERATIONS` (`tests/test_webapi_openapi.py`).
- Webhook request order in `CallbackRegister.invoke_webhook`: method (405) →
  `max_body_bytes` (413) → auth (401/403) → rate limit (429) → content-type
  and body parse (415) → callback. Raw body bytes are read once (HMAC uses
  them); comparisons use `hmac.compare_digest`; secrets never appear in
  responses or logs.
- Per-webhook auth replaces global bearer auth via `path_bypass` →
  `webhook_has_own_auth`; it is not layered. `bind_secret_refs` does not bind
  webhook auth policies; they resolve their `SecretRef` directly.
- MCP tools are defined in `webapi/mcp/server.py` (`_tools_for`) and
  implemented in `tools.py`. Mutating tools require `confirm: true`;
  `fire_event` is hidden unless `enable_fire_event`; `tail_logs` is
  intentionally not exposed.
- `RingBufferHandler` level stays `DEBUG`; level filtering happens in
  `get_entries()`/MCP `get_logs` (a level clamp once dropped TRACE). The SSE
  log stream reuses `subscribe()`/`unsubscribe()`; do not add a second path.

### Engine services

- `HttpCore`: one shared lazily-created session closed once on shutdown;
  bodies read fully; retry only connection errors, timeouts, 429, and 5xx.
- `HassCore`: registry snapshots refresh single-flight per registry (HA fires
  one `*_registry_updated` per entry; a fetch per event got Domovoy dropped
  for not keeping up). The HA-up wait aborts when the socket dies so the
  queued reconnect is not stuck behind the connection lock.
- `MqttCore`: one connection; the subscription registry lives in the core and
  is replayed on every reconnect. `publish()` is never buffered; it raises
  `DomovoyMqttNotConnectedError` while down. Typed parse failures are logged
  and dropped.
- `StorageCore`: stdlib `sqlite3` on a single-worker executor (serializes
  writes), WAL mode. `SecretRef` values are refused. Add tables with
  `CREATE TABLE IF NOT EXISTS` in `__create_schema` and bump the schema version.
- History persistence (`core/services/history/`): write-behind. Record sites
  only enqueue; SQLite errors are swallowed; reached through the module
  singleton `get_history_persistence`.
- Notify: `NotifyError` never carries credentials; the Telegram token is
  redacted from wrapped HTTP errors.
- Secrets: `SecretRef.value` resolves lazily on every access so vault hot
  reload propagates; vault failures never block app startup.

### ServEnts (cross-repo contract with the HA custom component)

- New wire fields are sent only when non-default (`restore_state: false`,
  non-empty `previous_servent_ids`, `available`) so older components ignore
  them through `extra=ALLOW_EXTRA`.
- `_prefix_servent_id` prefixes both `servent_id` and `previous_servent_ids`;
  keep one helper so the rules cannot drift.
- `set_to()`/`report()`/`set_available()` restore availability;
  `set_attributes()`/`set_unavailable()` do not.
- Controllable entities (light, cover, fan, climate, lock, valve, siren) share
  one `servent.entity_command` event filtered by `servent_id`; `report()`
  writes a dict state through `servents.update_state`. Their config dataclasses
  are slated to move into `servents-data-model`.
- `create_sensor` validates unit/device class (`plugins/servents/sensor_units.py`)
  before calling the service; unknown device classes pass through.
- Declarative descriptors are collected in `AppBaseWithoutConfig.__init_subclass__`
  (no metaclass, to avoid `Generic` conflicts) and created concurrently in
  `AppEngine.__initialize_app` after INITIALIZING and before `initialize()`.

### Tests

- High-signal checks for recent work: `tests/test_examples.py`,
  `tests/test_new_app.py`, `tests/test_testing_harness.py`.
