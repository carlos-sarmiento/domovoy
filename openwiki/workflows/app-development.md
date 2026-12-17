# App Development Workflow

This page summarizes how Domovoy apps are built and changed.

## Canonical app shape

A typical app module:

```python
from dataclasses import dataclass

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app


@dataclass(kw_only=True)
class MyConfig(AppConfigBase):
    entity_id: str


class MyApp(AppBase[MyConfig]):
    async def initialize(self) -> None:
        self.callbacks.listen_state(self.config.entity_id, self._on_change)

    async def _on_change(self) -> None:
        self.log.info("entity changed")


register_app(app_class=MyApp, app_name="my_app", config=MyConfig(entity_id="sensor.demo"))
```

The source rules behind this shape are `/domovoy/applications/__init__.py` and `/domovoy/applications/registration.py`:

- config classes inherit `AppConfigBase` or use `EmptyAppConfig`;
- app classes inherit `AppBase[TConfig]`;
- `initialize()` registers listeners, schedules, webhooks, entities, background
  tasks, or startup work;
- `finalize()` cleans up app-owned resources not managed by Domovoy;
- app files must end in the configured suffix, default `_apps.py`;
- `register_app_multiple()` registers multiple named instances from one
  class/config map.

Detailed tutorials live in `/docs/source/getting-started/first-app.md` and `/docs/source/guides/index.md`.

## Project and app scaffolding

Project setup:

```bash
domovoy init my-project
domovoy init my-project --defaults
domovoy init --defaults
```

`domovoy init` creates a `config.yml`, app directory, hello-world app,
`.gitignore`, and optionally encrypted secrets scaffolding
(`/docs/source/getting-started/init.md`, `/domovoy/cli_init.py`).

App scaffolding:

```bash
domovoy new-app my_app --template basic
domovoy new-app my_listener --template listener
domovoy new-app morning_task --template scheduled
domovoy new-app --from-example motion_light
```

The supported built-in templates in the parser are `basic`, `listener`, and
`scheduled`; `--from-example` copies bundled examples (`/domovoy/cli.py`,
`/domovoy/cli_new_app.py`). Recent commits added runnable examples and then made
`new-app` scaffold from them, so keep `/examples/`, `/tests/test_examples.py`,
and `/tests/test_new_app.py` aligned.

## Running and validating apps

Useful commands:

```bash
# Run the configured project
domovoy run --config config.yml

# Run with writes suppressed but reads/subscriptions active
domovoy run --config config.yml --dry-run

# Run a single file with minimal config
domovoy run-app ./examples/motion_light_apps.py

# Offline validation, no network and no running engine
domovoy validate --config config.yml

# Validate examples or standalone files without config
domovoy validate --no-config examples/motion_light_apps.py
```

`run-app` synthesizes or overrides config so only the given file is discovered.
If the file already matches `_apps.py`, that suffix is recognized; otherwise the
base filename is used as a synthesized suffix (`/domovoy/cli.py`, `/CLAUDE.md`).

`validate` uses collect-only registration instead of an active engine, so app
modules can be imported offline and suffix mismatches can be reported as
findings (`/domovoy/core/collect.py`, `/domovoy/core/validate.py`,
`/domovoy/applications/registration.py`).

## Callback and automation patterns

The callback plugin is a central app-authoring API
(`/domovoy/plugins/callbacks/`, `/domovoy/core/services/callback_register.py`).
Existing docs cover detailed syntax in:

- `/docs/source/guides/callbacks.md` — state, event, schedules, sun events,
  filters, `for_`, rate controls.
- `/docs/source/guides/declarative-decorators.md` — `@on_state`, `@on_event`,
  `@on_webhook`, `@daily`, `@every`, and related decorators.
- `/docs/source/guides/calendar-scheduling.md` — calendar-oriented scheduling.
- `/docs/source/guides/background-tasks.md` — app-scoped background tasks.
- `/docs/source/guides/state-machine.md` — state-machine helper.

Tests are often the clearest behavioral source for edge cases:

- `/tests/test_listener_filters.py`
- `/tests/test_rate_controls.py`
- `/tests/test_declarative_decorators.py`
- `/tests/test_cron_scheduling.py`
- `/tests/test_when_guards.py`
- `/tests/test_calendar.py`
- `/tests/test_timer_handle.py`

## Plugin usage map

Every app receives the plugin attributes declared on `AppBaseWithoutConfig`
(`/domovoy/applications/__init__.py`). Start with these docs when changing or
using a plugin:

| Plugin           | User docs                                                                           | Source                                                         |
| ---------------- | ----------------------------------------------------------------------------------- | -------------------------------------------------------------- |
| `self.callbacks` | `/docs/source/guides/callbacks.md`, `/docs/source/guides/declarative-decorators.md` | `/domovoy/plugins/callbacks/`                                  |
| `self.hass`      | `/docs/source/guides/hass.md`, `/docs/source/guides/type-stubs.md`                  | `/domovoy/plugins/hass/`                                       |
| `self.servents`  | `/docs/source/guides/servents.md`                                                   | `/domovoy/plugins/servents/`                                   |
| `self.http`      | `/docs/source/guides/http.md`                                                       | `/domovoy/plugins/http/`, `/domovoy/core/services/http/`       |
| `self.notify`    | `/docs/source/guides/notify.md`, `/docs/source/guides/notifications.md`             | `/domovoy/plugins/notify/`, `/domovoy/core/services/notify/`   |
| `self.mqtt`      | `/docs/source/guides/mqtt.md`                                                       | `/domovoy/plugins/mqtt/`, `/domovoy/core/services/mqtt/`       |
| `self.llm`       | `/docs/source/guides/llm.md`                                                        | `/domovoy/plugins/llm/`, `/domovoy/core/services/llm/`         |
| `self.storage`   | `/docs/source/guides/storage.md`                                                    | `/domovoy/plugins/storage/`, `/domovoy/core/services/storage/` |
| `self.tasks`     | `/docs/source/guides/background-tasks.md`                                           | `/domovoy/plugins/tasks/`                                      |
| `self.apps`      | `/docs/source/guides/inter-app-communication.md`                                    | `/domovoy/plugins/apps/`                                       |
| `self.meta`      | web API/MCP action docs and source comments                                         | `/domovoy/plugins/meta/`, `/domovoy/core/mcp_actions.py`       |

## Runnable example gallery

Examples are first-class, tested documentation. `/docs/source/examples/index.md`
maps each docs topic to a file under `/examples/` and shows both copy and
direct-run commands.

Current runnable files:

- `/examples/motion_light_apps.py` — state listeners, `for_`, timer handles,
  light services.
- `/examples/thermostat_schedule_apps.py` — schedules, day filters, `when=`
  guards, climate services.
- `/examples/webhook_ingester_apps.py` — authenticated text webhook into a
  ServEnt sensor.
- `/examples/library_usage_apps.py` — registering a ready-made library app.
- `/examples/entity_dashboard_apps.py` — declarative ServEnt sensor/switch/select/callbacks.
- `/examples/presence_notify_apps.py` — presence helpers and actionable HA
  mobile notifications.
- `/examples/standalone_poller_apps.py` — HTTP polling, `poll_into`, ServEnt
  target, notify plugin.
- `/examples/state_machine_apps.py` — state-machine helper with ServEnt mirroring.

Run directly:

```bash
domovoy run-app examples/motion_light_apps.py
```

Scaffold from an example:

```bash
domovoy new-app --from-example motion_light
```

## Reusable app library

`/domovoy/library/__init__.py` exports ready-made app classes and config
dataclasses. They are classes only, not registrations; users import them and
call `register_app()` in their own `*_apps.py` file.

Available library apps:

- `MotionActivatedLight` / `MotionActivatedLightConfig`
- `DoorOpenAlert` / `DoorOpenAlertConfig`
- `LeakAlert` / `LeakAlertConfig`
- `BatteryMonitor` / `BatteryMonitorConfig`

Use `/docs/source/guides/library.md`, `/examples/library_usage_apps.py`, and
`/tests/test_library_apps.py` before modifying these. Maintain the distinction
between reusable class behavior and deployment-specific registration/config.

## Recipes and integrations

Recipes encode product-level workflows that are more specific than a generic
plugin guide:

- OwnTracks presence: typed location payload plus distance/geofence helpers
  (`/domovoy/recipes/owntracks.py`, `/docs/source/recipes/owntracks.md`,
  `/tests/test_owntracks_recipe.py`).
- Open-Meteo weather: typed API models and weather polling examples
  (`/domovoy/integrations/openmeteo.py`,
  `/docs/source/recipes/weather-openmeteo.md`,
  `/tests/test_integration_openmeteo.py`).
- Linking two Domovoy instances: signed webhooks plus outbound HTTP; the docs
  present this as a recipe, not a full federation layer
  (`/docs/source/recipes/linking-two-domovoys.md`).

## Skills and agent workflows

The `/skills/` directory contains agent/operator playbooks, including app
creation, CLI use, debugging, review, callbacks, and mixins. Treat these as
workflow aids, but verify commands against source before changing code. One
drift to watch: some skill text may describe future or older `new-app` flags;
the parser in `/domovoy/cli.py` is the current authority for supported CLI
options.
