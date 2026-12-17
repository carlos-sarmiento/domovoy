# Testing and Change Guide

This page summarizes testing expectations and change guidance.

## Baseline checks

From `/pyproject.toml` and `/CLAUDE.md`, the usual development checks are:

```bash
uv sync
uv run pytest -q
uv run pyright
uv run ruff check .
```

For focused changes, run targeted pytest files first, then broader checks. The
test suite is extensive and intentionally acts as executable documentation for
app behavior, CLI behavior, integrations, web surfaces, and operations.

## Test configuration

`/pyproject.toml` configures pytest:

- tests live under `/tests`;
- files match `test_*.py`;
- `pytest-asyncio` runs in auto mode;
- `production_apps` is a marker for tests that import a local production app
  repository when available.

Ruff has many project-specific ignores, especially for tests and CLI scripts. Do
not "clean up" lint settings incidentally; they encode current project
tradeoffs.

## Deterministic app testing harness

`/domovoy/testing/` is the main in-process testing API for Domovoy apps. The
public harness is `TestHarness` in `/domovoy/testing/harness.py`; exports are
collected in `/domovoy/testing/__init__.py`.

Capabilities observed from source and docs:

- builds app wrappers and real plugins without starting the full engine;
- fake Home Assistant state/event bus via `FakeHassCore`;
- deterministic clock and schedule advancement via `FakeClock`;
- service-call recording and assertions via `ServiceCalls`;
- recording HTTP and notify stubs;
- temporary SQLite storage;
- declarative callback registration;
- `from_module()` collection for registered apps in a file;
- automatic app `initialize()`/`finalize()` lifecycle.

Use `/docs/source/guides/testing.md` and `/tests/test_testing_harness.py` for
examples. Recent git history added this harness and then improved event
dispatch, so changes in callbacks, time, ServEnt buttons, or service-call
behavior should include harness tests.

## Source area to test map

| Change area                 | Key source                                                                                            | High-signal tests                                                                                                                                                                                                                                                                                                                                   |
| --------------------------- | ----------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| CLI parser/commands         | `/domovoy/cli.py`, `cli_*.py`                                                                         | `/tests/test_cli_smoke.py`, `/tests/test_cli_run_app.py`, `/tests/test_cli_ops.py`, `/tests/test_init.py`, `/tests/test_new_app.py`, `/tests/test_cli_backup.py`, `/tests/test_cli_config.py`, `/tests/test_cli_stubs.py`                                                                                                                           |
| Engine lifecycle            | `/domovoy/app.py`, `/domovoy/core/engine/engine.py`, `/domovoy/core/app_infra.py`                     | `/tests/test_engine_lifecycle.py`, `/tests/test_engine_restart_app.py`, `/tests/test_graceful_shutdown.py`, `/tests/test_engine_exception_handling.py`, `/tests/test_startup_summary.py`                                                                                                                                                            |
| App registration/validation | `/domovoy/applications/registration.py`, `/domovoy/core/collect.py`, `/domovoy/core/validate.py`      | `/tests/test_validate.py`, `/tests/test_check_command.py`, `/tests/test_config_errors.py`, `/tests/test_registration_summary.py`                                                                                                                                                                                                                    |
| Callbacks/scheduling        | `/domovoy/plugins/callbacks/`, `/domovoy/core/services/callback_register.py`                          | `/tests/test_listeners.py`, `/tests/test_listener_filters.py`, `/tests/test_rate_controls.py`, `/tests/test_declarative_decorators.py`, `/tests/test_cron_scheduling.py`, `/tests/test_when_guards.py`, `/tests/test_scheduling.py`, `/tests/test_calendar.py`, `/tests/test_timer_handle.py`                                                       |
| Home Assistant integration  | `/domovoy/plugins/hass/`                                                                              | `/tests/test_hass_plugin.py`, `/tests/test_hass_service_targets.py`, `/tests/test_hass_registry.py`, `/tests/test_hass_history.py`, `/tests/test_hass_template_rendering.py`, `/tests/test_hass_conversation.py`, `/tests/test_hass_trigger_builders.py`, `/tests/test_hass_scenes.py`, `/tests/test_hass_media_tts.py`, `/tests/test_hass_todo.py` |
| ServEnts                    | `/domovoy/plugins/servents/`                                                                          | `/tests/test_servent_*.py`, `/tests/test_dashboard.py`                                                                                                                                                                                                                                                                                              |
| Web API / GraphQL           | `/domovoy/core/services/webapi/`                                                                      | `/tests/test_webapi_graphql_security.py`, `/tests/test_graphql_entities.py`, `/tests/test_graphql_callback_history.py`, `/tests/test_graphql_reloads.py`, `/tests/test_healthz_endpoint.py`, `/tests/test_metrics_endpoint.py`, `/tests/test_log_stream.py`                                                                                         |
| MCP                         | `/domovoy/core/services/webapi/mcp/`, `/domovoy/core/mcp_actions.py`                                  | `/tests/test_mcp_*.py`                                                                                                                                                                                                                                                                                                                              |
| Webhooks                    | `/domovoy/plugins/callbacks/`, `/domovoy/core/services/webapi/__init__.py`                            | `/tests/test_webhook_auth.py`, `/tests/test_webhook_body_types.py`, `/tests/test_webhook_callbacks.py`, `/tests/test_webhook_e2e.py`, `/tests/test_webhook_rate_limit.py`                                                                                                                                                                           |
| MQTT                        | `/domovoy/plugins/mqtt/`, `/domovoy/core/services/mqtt/`                                              | `/tests/test_mqtt_plugin.py`                                                                                                                                                                                                                                                                                                                        |
| HTTP/notify/LLM             | `/domovoy/plugins/http/`, `/domovoy/plugins/notify/`, `/domovoy/plugins/llm/`, matching core services | `/tests/test_http_plugin.py`, `/tests/test_notify_plugin.py`, `/tests/test_llm_plugin.py`, `/tests/test_failure_notifications.py`                                                                                                                                                                                                                   |
| Storage/history             | `/domovoy/plugins/storage/`, `/domovoy/core/services/storage/`, `/domovoy/core/services/history/`     | `/tests/test_storage.py`, `/tests/test_history_persistence.py`, `/tests/test_callback_history.py`, `/tests/test_reload_history.py`                                                                                                                                                                                                                  |
| Secrets                     | `/domovoy/core/services/secrets/`, `/domovoy/cli_secrets.py`                                          | `/tests/test_secret_ref.py`, `/tests/test_secrets_*.py`                                                                                                                                                                                                                                                                                             |
| Examples/gallery            | `/examples/`, `/docs/source/examples/`, `/domovoy/cli_new_app.py`                                     | `/tests/test_examples.py`, `/tests/test_new_app.py`                                                                                                                                                                                                                                                                                                 |
| Library/recipes             | `/domovoy/library/`, `/domovoy/recipes/`, `/domovoy/integrations/`                                    | `/tests/test_library_apps.py`, `/tests/test_owntracks_recipe.py`, `/tests/test_integration_openmeteo.py`                                                                                                                                                                                                                                            |

## Change guidance by scenario

The scenarios below describe how to approach common changes.

### Adding or changing app APIs

Start with the plugin source and existing guide page. Update the app-level API,
tests, examples if needed, and Sphinx docs. For public APIs, also inspect
`/skills/` for workflow instructions that may drift.

Always check:

- whether the API works when Home Assistant is disabled;
- whether dry-run should suppress writes;
- whether `SecretRef` should be supported;
- whether app-owned tasks/callbacks are cleaned up on termination;
- whether the testing harness needs fake/stub support.

### Changing callbacks, schedules, or time

This area is cross-cutting. It touches `CallbackRegister`, app wrappers,
history, harness fake time, declarative decorators, and examples. Run
callback/scheduling tests plus `/tests/test_testing_harness.py` and at least one
runnable example test.

Watch for:

- stable-state `for_` semantics;
- debounce/throttle/rate controls;
- cancellation on app termination/reload;
- callback history capture and payload truncation;
- fake clock parity with runtime behavior.

### Changing web/API/security behavior

Before editing web API or auth code, read `/domovoy/core/configuration.py` and
`/domovoy/core/services/webapi/__init__.py`. Preserve documented defaults unless
intentionally changing the security model.

Security-sensitive checks:

- GraphQL auth and query limits;
- webhook global auth vs per-webhook auth bypass;
- HMAC signing/testing behavior;
- MCP activation and `enable_fire_event` gate;
- dashboard static page vs GraphQL data boundary;
- unauthenticated `/healthz` and `/metrics` intentional exposure;
- log-stream query-token behavior for browser `EventSource`.

Run matching GraphQL/webhook/MCP/log-stream tests.

### Changing Home Assistant or ServEnts behavior

HA and ServEnts are the largest domain surfaces. Prefer small, well-tested
changes. Check typed stubs, entity/service target behavior, optional HA mode,
reconnect semantics, dry-run suppression of writes, and ServEnt
validation/restore/availability.

Run relevant `/tests/test_hass*.py` or `/tests/test_servent_*.py` files, plus
examples if public app behavior changes.

### Changing CLI behavior

`/domovoy/cli.py` is the parser authority. Supporting modules implement
behavior. If commands/options change, update:

- Sphinx docs under `/docs/source/getting-started/` or `/docs/source/guides/`;
- `/skills/` playbooks if they mention the command;
- OpenWiki if the change affects core workflows;
- parser tests and command-specific tests.

### Changing examples or reusable library apps

Examples are runnable docs. If public APIs change, update `/examples/`,
`/docs/source/examples/`, and `/tests/test_examples.py` together. The library is
not auto-registered; maintain the class-only contract in
`/domovoy/library/__init__.py` and user registration examples in
`/examples/library_usage_apps.py`.

## Documentation update guidance

Existing Sphinx docs are detailed and should remain the canonical user manual.
OpenWiki should stay concise and map-oriented. When a change adds a major
domain, update:

- `/openwiki/quickstart.md` if navigation or core project identity changes;
- the relevant page under `/openwiki/architecture/`, `/openwiki/workflows/`, or
  `/openwiki/operations/`;
- `/openwiki/testing-and-change-guide.md` if tests/checks/source maps change.

Also ensure top-level `/AGENTS.md` or `/CLAUDE.md` continues to reference `/openwiki/quickstart.md`.
