# Runtime Architecture

This page summarizes Domovoy runtime architecture.

## High-level shape

Domovoy is an async Python process with one central `AppEngine` that owns shared
services and app lifecycle. User apps are Python modules imported from
`app_path`; registration calls in those modules create app instances and attach
app-scoped plugins. Home Assistant, MQTT, HTTP, storage, notifications, LLM,
secrets, web API, history, and shell support are engine-owned services
(`/domovoy/core/engine/engine.py`).

The primary runtime path is:

1. CLI parses a command and loads configuration (`/domovoy/cli.py`, `/domovoy/core/configuration.py`).
2. `domovoy.app.start()` inserts the app-path parent into `sys.path`, optionally
   installs app dependencies, constructs `AppEngine`, sets it as the active
   engine for registration, starts the engine, starts dependency tracking, emits
   startup summary, then waits for a stop event (`/domovoy/app.py`).
3. `DependencyTracker` imports app files matching the configured suffix and
   watches for changes
   (`/domovoy/core/dependency_tracking/dependency_tracker.py`).
4. App modules call `register_app()` or `register_app_multiple()`, which
   schedule registration on the active engine
   (`/domovoy/applications/registration.py`).

## Configuration model

Configuration is YAML deserialized into dataclasses in
`/domovoy/core/configuration.py`. Important top-level concepts include:

- `app_path`, `app_suffix`, `timezone`, and `install_pip_dependencies`;
- optional `hass_url` and `hass_access_token` for Home Assistant;
- `webapi` with GraphQL, webhooks, MCP, log stream, dashboard, and metrics settings;
- optional `mqtt`, `llm`, `notify`, and `secrets` blocks;
- storage and history-persistence settings;
- watchdog, health-device, reload-history, callback-history,
  failure-notification, error-digest, dry-run, and shell settings.

`WebApiConfig.server_enabled` returns true if any web surface is enabled.
Validation is fail-fast for missing required auth tokens on GraphQL, webhooks,
MCP, and log-stream surfaces when their `auth_required` flags are true
(`/domovoy/core/configuration.py`).

## Engine-owned services

`AppEngine.__init__` wires the runtime. Major services and responsibilities:

- `EventListener` and `CallbackRegister` for internal events, Home Assistant
  events, schedules, webhooks, and MQTT callbacks.
- `HassCore` when HA is configured, including state cache and WebSocket
  connection behavior.
- `HttpCore` for a shared `aiohttp.ClientSession` used by outbound HTTP, notify,
  and LLM code.
- `NotifyCore` for HA-independent notification channels, built from `notify` config.
- `LlmCore` if `llm` is configured.
- `MqttCore` if `mqtt` is configured; it reconnects and replays subscriptions.
- `StorageCore` for SQLite-backed app storage; optional history persistence
  layers on the same DB.
- `SecretsVault` and `SecretsFileWatcher` if `secrets` is configured.
  `SecretRef` values are bound so tokens and credentials can resolve lazily and
  rotate on vault reload.
- `DomovoyWebApi` if any web surface is enabled.
- `WatchdogSupervisor`, failure notifier, health-device app, error digest task,
  and optional `ShellServer`.

Source: `/domovoy/core/engine/engine.py`.

## Startup and shutdown order

`AppEngine.start()` starts services in a deliberate order: history persistence,
event listener, callback register, MQTT connection loop, web API, secrets
watcher, Home Assistant core, internal health app, error digest task, and shell
server (`/domovoy/core/engine/engine.py`). `domovoy.app.start()` starts
dependency tracking after the engine is running (`/domovoy/app.py`).

Shutdown is defensive and mostly reverse ordered: shell, watchdog, secrets
watcher, apps, web API, callback register, event listener, HA core, MQTT core,
HTTP core, history persistence, storage. `domovoy.app.start()` also cancels
remaining asyncio tasks and shuts down HTTP loggers in a `finally` block
(`/domovoy/app.py`, `/domovoy/core/engine/engine.py`).

## App lifecycle

The user-facing app base classes are in `/domovoy/applications/__init__.py`:

- `AppConfigBase` is the base for config dataclasses.
- `EmptyAppConfig` is used for apps without config fields.
- `AppBase[TConfig]` injects `config` and all plugins.
- `initialize()` and `finalize()` are async lifecycle hooks.

Registration rules in `/domovoy/applications/registration.py`:

- `register_app()` registers one app instance.
- `register_app_multiple()` registers the same class with multiple named configs.
- App modules must end with `{app_suffix}.py`, default `_apps.py`; collect-only
  validation records suffix mismatches instead of starting the engine.
- `watchdog=False` opts an app out of automatic watchdog restarts while the
  global watchdog remains enabled.

Engine registration then validates class/config, creates an `AppRegistration`
and `AppWrapper`, builds plugins, binds config `SecretRef`s, instantiates the
app, creates declared ServEnt entities, calls `initialize()`, marks the wrapper
running, registers callbacks and declarative callbacks, and updates
health/summary state (`/domovoy/core/engine/engine.py`,
`/domovoy/core/app_infra.py`).

## Plugin architecture

The base plugin type is small (`/domovoy/plugins/plugins.py`), but the plugin
set is hard-wired in `AppEngine.__build_app_instance()`. This is not currently a
general third-party plugin registry. App authors use the injected attributes on
`self`:

- `self.callbacks` — state/event/webhook/MQTT/scheduler callback registration.
- `self.hass` — Home Assistant states, services, events, registries, helper APIs.
- `self.servents` — create and update Home Assistant entities through ServEnts.
- `self.http` — outbound HTTP helpers over shared engine session.
- `self.notify` — HA-independent notifications and notification helpers.
- `self.llm` — LLM completion/extraction when configured.
- `self.mqtt` — direct broker publish/subscribe when configured.
- `self.storage` — durable app-scoped storage.
- `self.tasks` — app-owned background tasks that are cancelled on termination.
- `self.apps`, `self.conditions`, `self.meta`, `self.log`, `self.utils`,
  `self.time` — app coordination, guards, metadata/actions, logging, utility,
  and time helpers.

## Hot reload and dependency tracking

`DependencyTracker` watches `app_path`, imports files ending in the configured
suffix, tracks dependencies, and asks the engine to reload affected apps/modules
on changes (`/domovoy/core/dependency_tracking/dependency_tracker.py`).
Reload-on-demand is also exposed to the web API/GraphQL/MCP/ops CLI through
engine service resources.

When documenting or modifying reload behavior, distinguish:

- **restart app instance**: terminate and re-initialize an already loaded app registration;
- **reload module/code**: re-import affected Python modules and replace app registrations.

The reload-history subsystem records recent reload outcomes
(`/domovoy/core/reload_history.py`), and tests such as
`/tests/test_reload_history.py`, `/tests/test_graphql_reloads.py`, and
`/tests/test_mcp_reloads.py` cover external visibility.

## Web API surfaces

The web API is built in `/domovoy/core/services/webapi/__init__.py` using aiohttp.

Routes and behavior:

- `GET /healthz` is registered whenever the web server runs and is unauthenticated.
- `GET /metrics` is optional and unauthenticated when enabled.
- `/graphql` is optional; auth uses bearer middleware when configured. Query
  limits include max depth, fields, aliases, and development-mode introspection.
- `/apps/{app_name}/{webhook_path:.*}` supports POST and GET at the aiohttp
  route level. The callback invocation layer enforces the methods each webhook
  registered.
- `GET /logs/stream` is optional SSE log streaming.
- `/mcp` is optional MCP Streamable HTTP. Tool disclosure can require
  activation; the generic `fire_event` tool is disabled by default and
  config-gated.
- `/` can serve a static dashboard; the dashboard itself has no data and depends
  on authenticated GraphQL for reads/actions.

GraphQL schema construction is in `/domovoy/core/services/webapi/schema.py`. MCP
tools are in `/domovoy/core/services/webapi/mcp/tools.py`. App-callable MCP
actions require explicit opt-in through `meta.expose_mcp_action(...)`, while the
generic Home Assistant event fire tool is separately gated.

## Optional Home Assistant mode

If HA credentials are absent, `AppEngine` constructs no `HassCore` and logs a
clear warning. Apps can still run non-HA workflows. Code that depends on HA
should either be deployed only with HA configured or guard with
`self.hass.is_enabled()` as described in
`/docs/source/getting-started/configuration.md`.

If HA is enabled, `HassCore` owns the WebSocket connection and event/state cache
(`/domovoy/plugins/hass/core.py`, `/domovoy/plugins/hass/api.py`). HA reconnect
behavior matters because dependent apps can be stopped and restarted when the HA
service availability changes.
