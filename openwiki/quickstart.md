# OpenWiki Quickstart

This page orients readers to the OpenWiki documentation set.

## What this repository is

Domovoy is a Python automation framework for Home Assistant users who want to
write automations in typed, async Python instead of YAML, Node-RED, or n8n. It
is inspired by AppDaemon but is a new async/await-first codebase. The README
explicitly marks the project as beta, while noting it has been used to run the
maintainer's home since 2023 (`/README.md`).

The package is published as `domovoy` version `0.14`, requires Python
`>=3.14.2`, and exposes the CLI entrypoint `domovoy = "domovoy.cli:main"`
(`/pyproject.toml`). The CLI starts the runtime, scaffolds apps/projects,
validates app modules, generates Home Assistant typing stubs, operates a running
instance, manages backups, and manages encrypted secrets (`/domovoy/cli.py`).

## How to navigate this wiki

- [Runtime architecture](architecture/runtime.md) explains process startup, the
  engine, app lifecycle, plugins, web surfaces, and hot reload.
- [App development workflow](workflows/app-development.md) explains how to
  write, scaffold, validate, and run apps.
- [Product and automation domains](workflows/product-domains.md) summarizes the
  main business domains: Home Assistant, ServEnts, webhooks, MQTT, HTTP,
  recipes, reusable app library, and examples.
- [Operations and security](operations/runtime-ops-security.md) covers
  configuration, deployment, web API, CLI ops, secrets, observability, backups,
  and security boundaries.
- [Testing and change guide](testing-and-change-guide.md) maps source areas to
  tests and gives future-agent guidance.

Use the existing Sphinx documentation as the detailed user manual. OpenWiki is
the orientation layer: it points to the right source files and docs, and
highlights the architecture and change hazards future agents should understand
first.

## First commands for a developer

```bash
uv sync
uv run pytest -q
uv run pyright
uv run ruff check .
```

Common runtime commands from `/domovoy/cli.py` and `/CLAUDE.md`:

```bash
# Start with config.yml
domovoy run --config config.yml

# Start with real reads but suppressed writes
domovoy run --config config.yml --dry-run

# Run one app file, useful for examples and reproductions
domovoy run-app ./examples/motion_light_apps.py

# Offline validation of config and app registration
domovoy validate --config config.yml

# Environment / Home Assistant diagnostics
domovoy doctor --config config.yml

# Combined pre-start check
domovoy check --config config.yml
```

The root `README.md` recommends Docker for real deployments and includes a
minimal config. The Sphinx docs under `/docs/source/` provide detailed
getting-started, guides, examples, recipes, and API pages. Key entrypoints:

- `/docs/source/index.md` — Sphinx documentation root.
- `/docs/source/getting-started/init.md` — `domovoy init` project wizard.
- `/docs/source/getting-started/configuration.md` — YAML configuration reference.
- `/docs/source/getting-started/first-app.md` — first app tutorial.
- `/docs/source/guides/index.md` — guide index and quick plugin reference.
- `/docs/source/examples/index.md` — runnable examples copied from `/examples/`.

## Main repository areas

| Path                                             | Purpose                                                                                                                                                                                          |
| ------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `/domovoy/app.py`                                | Runtime bootstrap: config is already loaded by CLI, app path is added to `sys.path`, requirements may install, `AppEngine` starts, dependency tracking starts, and graceful shutdown is handled. |
| `/domovoy/cli.py` plus `cli_*.py`                | User and operator command surface: run, run-app, init, new-app, validate, doctor, check, stubs, shell, ops, webhooks, backup/restore, config, secrets.                                           |
| `/domovoy/core/`                                 | Engine internals, configuration, validation, dependency tracking, watchdog, health device, logging, services.                                                                                    |
| `/domovoy/core/services/`                        | Engine-owned shared services: callback registry, event listener, HTTP, MQTT, LLM, notify, secrets, storage, web API, history, shell.                                                             |
| `/domovoy/applications/`                         | App base classes, registration functions, decorators, and typed helper types.                                                                                                                    |
| `/domovoy/plugins/`                              | App-scoped plugin API exposed as `self.hass`, `self.callbacks`, `self.servents`, `self.http`, `self.notify`, `self.mqtt`, `self.storage`, etc.                                                   |
| `/domovoy/library/`                              | Ready-made automation app classes: motion light, door-open alert, leak alert, battery monitor.                                                                                                   |
| `/domovoy/recipes/` and `/domovoy/integrations/` | Reusable recipe/integration code such as OwnTracks payload helpers and Open-Meteo models.                                                                                                        |
| `/domovoy/testing/`                              | Deterministic in-process app testing harness with fake Home Assistant, fake clock, and service-call assertions.                                                                                  |
| `/examples/`                                     | Runnable app gallery. Recent commits added and type-checked these examples, and `domovoy new-app --from-example` can scaffold from them.                                                         |
| `/docs/source/`                                  | Sphinx documentation, which is the detailed user guide set.                                                                                                                                      |
| `/skills/`                                       | Agent/operator playbooks for app creation, CLI use, debugging, review, callbacks, and mixins.                                                                                                    |
| `/tests/`                                        | Broad pytest suite covering runtime, CLI, integrations, web API, ServEnts, recipes, and testing harness.                                                                                         |

## Core concepts to understand first

The concepts below are useful starting points for the repository.

### Apps

A Domovoy app is usually a class inheriting `AppBase[TConfig]`, where `TConfig`
inherits `AppConfigBase`. `initialize()` registers listeners, schedules,
entities, or background work; `finalize()` cleans up anything not already owned
by Domovoy. Apps are registered with `register_app()` or
`register_app_multiple()` from files ending in the configured suffix, default
`_apps.py` (`/domovoy/applications/__init__.py`,
`/domovoy/applications/registration.py`).

### Plugins

Apps access functionality through injected plugins on `self`: `callbacks`,
`hass`, `servents`, `http`, `notify`, `llm`, `mqtt`, `storage`, `tasks`, `apps`,
`conditions`, `meta`, `log`, `utils`, and `time`. Plugin instances are
app-scoped; shared network/storage resources are engine-owned
(`/domovoy/core/engine/engine.py`, `/domovoy/plugins/`).

### Optional Home Assistant

Home Assistant is first-class but optional. If `hass_url` and
`hass_access_token` are omitted, Domovoy logs that it is running without HA and
`hass.*` calls raise a not-enabled error. Standalone apps can still use
scheduling, webhooks, HTTP, MQTT, LLM, notifications, and storage
(`/domovoy/core/engine/engine.py`,
`/docs/source/getting-started/configuration.md`).

### ServEnts

ServEnts is a Home Assistant custom component integration that lets Domovoy
create HA devices and entities from Python. It is optional, but many advanced
home-control flows use it for sensors, switches, buttons, select/text/datetime
entities, locks, valves, sirens, climate, and dashboard-like controls
(`/docs/source/guides/servents.md`, `/domovoy/plugins/servents/`).

### Web API and ops surfaces

When enabled, the aiohttp web server can expose GraphQL, webhooks, MCP, SSE log
streaming, dashboard, `/healthz`, and `/metrics`. GraphQL/webhooks/log
stream/MCP have configurable auth behavior; `/healthz` is always registered when
the server runs and `/metrics` is intentionally unauthenticated when enabled
(`/domovoy/core/configuration.py`, `/domovoy/core/services/webapi/__init__.py`).

## Recent development context

Recent git history shows active investment in developer ergonomics:

- deterministic app testing harness under `/domovoy/testing/` and `/docs/source/guides/testing.md`;
- runnable examples under `/examples/` and docs pages that literal-include them;
- `domovoy new-app --from-example` scaffolding from bundled examples;
- reusable automation app library under `/domovoy/library/`.

Future changes should preserve the examples and tests as executable
documentation: `/tests/test_examples.py`, `/tests/test_new_app.py`, and
`/tests/test_testing_harness.py` are high-signal checks for this recent work.
