# Product and Automation Domains

This page summarizes Domovoy product and automation domains.

## Product positioning

Domovoy's product promise is "Python-first home automation" for users who want
the expressiveness of Python, async I/O, type checking, hot reload, and
testability around Home Assistant and related home systems. The README names
these differentiators: ServEnts entity creation, type safety, Python-first
automations, async performance, hot reload, webhooks, optional Home Assistant,
encrypted secrets vault, and GraphQL web API (`/README.md`).

The codebase supports both classic Home Assistant automation and standalone
automation workflows where Domovoy handles webhooks, MQTT, HTTP polling,
notifications, LLM calls, storage, and scheduling without HA.

## Home Assistant automation

Home Assistant is the primary integration domain. Domovoy can:

- read entity states and typed full-state objects;
- listen to HA state changes and events;
- call services through generated typed stubs or generic calls;
- target entities, areas, floors, devices, and labels;
- inspect registries and history;
- use HA mobile notifications and persistent notifications;
- create HA entities with ServEnts.

Sources: `/domovoy/plugins/hass/`, `/docs/source/guides/hass.md`,
`/docs/source/guides/type-stubs.md`, `/tests/test_hass_plugin.py`,
`/tests/test_hass_service_targets.py`, `/tests/test_hass_registry.py`,
`/tests/test_hass_history.py`, `/tests/test_hass_template_rendering.py`.

Change caution: HA can be disabled. App and plugin changes should preserve the
not-configured behavior documented in
`/docs/source/getting-started/configuration.md` and implemented in
`/domovoy/core/engine/engine.py`.

## ServEnts entity creation

ServEnts is a major product surface: it lets Python apps create Home Assistant
devices/entities instead of requiring users to pre-create helpers in HA. The
plugin supports imperative and declarative entity definitions, device info,
validation, restore state, availability, and many HA entity categories. The
source is under `/domovoy/plugins/servents/`, with extensive user docs in
`/docs/source/guides/servents.md` and broad tests named
`/tests/test_servent_*.py`.

Representative supported domains from tests and docs include sensors, binary
sensors, switches, buttons, select, text, datetime, locks, valves, sirens,
climate, and event-like entities. Prefer source and tests for current behavior.

## Callback-driven automation

Most user automations are callback-driven: state changes, HA events, local
events, webhooks, MQTT messages, schedules, sun events, stable-state timers,
filters, guards, debounce/throttle/rate controls, and declarative decorators.
The callback register is an engine service
(`/domovoy/core/services/callback_register.py`), while apps use
`/domovoy/plugins/callbacks/`.

The business domains in examples and tests include:

- motion-activated lights;
- thermostat and climate schedules;
- presence notifications;
- door-open alerts;
- leak alerts;
- low-battery monitoring;
- state-machine-based automations;
- dashboard/control entities.

Use `/docs/source/guides/callbacks.md`,
`/docs/source/guides/declarative-decorators.md`, and `/examples/` as the
user-facing map.

## Webhooks and external event ingestion

Domovoy receives HTTP requests through `/apps/{app_name}/{webhook_path}` when
webhooks are enabled (`/domovoy/core/services/webapi/__init__.py`). Callback
registration tracks body type, response/no-response behavior, allowed methods,
body size limits, rate limits, and auth policy. The route accepts GET and POST;
the callback invocation layer enforces methods opted in by each webhook.

User docs: `/docs/source/guides/webhooks.md`. Tests:
`/tests/test_webhook_auth.py`, `/tests/test_webhook_body_types.py`,
`/tests/test_webhook_callbacks.py`, `/tests/test_webhook_e2e.py`,
`/tests/test_webhook_rate_limit.py`.

Product examples:

- webhook ingester example writing text into a ServEnt sensor (`/examples/webhook_ingester_apps.py`);
- OwnTracks HTTP location payloads (`/domovoy/recipes/owntracks.py`);
- linking two Domovoy instances by signed webhooks plus outbound HTTP (`/docs/source/recipes/linking-two-domovoys.md`).

## MQTT and standalone device integrations

MQTT is optional and independent of Home Assistant. `MqttCore` is created only
when `mqtt` config exists, reconnects with backoff, and replays subscriptions;
publishes while down raise rather than buffer according to source discovery in
`/domovoy/core/services/mqtt/`. App APIs live under `/domovoy/plugins/mqtt/`;
docs are in `/docs/source/guides/mqtt.md`; tests are in
`/tests/test_mqtt_plugin.py`.

The intended product space includes Zigbee2MQTT, OwnTracks, Frigate, Tasmota,
ESP sensors, and any custom broker workflow. Apps should handle MQTT-not-enabled
errors if they are meant to be reusable in standalone/HA-less projects.

## Outbound HTTP and weather/polling

The outbound HTTP plugin uses a shared engine `HttpCore` session
(`/domovoy/core/services/http/`, `/domovoy/plugins/http/`). It supports typed
and retrying HTTP patterns documented in `/docs/source/guides/http.md` and
tested in `/tests/test_http_plugin.py`. Dry-run mode suppresses non-GET writes,
as noted in `/domovoy/app.py` and source comments.

Weather/polling is represented by:

- Open-Meteo typed dataclasses in `/domovoy/integrations/openmeteo.py`;
- `/docs/source/recipes/weather-openmeteo.md`;
- `/examples/standalone_poller_apps.py`;
- `/tests/test_integration_openmeteo.py`.

## Notifications

There are two notification concepts:

- HA-related notifications and app-failure notifications
  (`/docs/source/guides/notifications.md`,
  `/domovoy/core/failure_notifications.py`).
- HA-independent provider notifications through `notify` config and plugin,
  including ntfy/Telegram/Pushover-style channels
  (`/docs/source/guides/notify.md`, `/domovoy/core/services/notify/`,
  `/domovoy/plugins/notify/`).

Notifications are part of runtime observability as well as app business logic.
Watch tests such as `/tests/test_notify_plugin.py`,
`/tests/test_failure_notifications.py`, and
`/tests/test_notification_helper.py`.

## LLM helper

The LLM helper is optional and configured under `llm`. `LlmCore` is only
constructed when configured; credentials can be `SecretRef`s and resolve lazily
(`/domovoy/core/engine/engine.py`). App APIs live in `/domovoy/plugins/llm/`;
docs are in `/docs/source/guides/llm.md`; tests are in
`/tests/test_llm_plugin.py`.

This is a product integration surface for summarization/extraction workflows,
not a dependency required for normal automation.

## Persistent app state and history

Domovoy has per-app durable storage through `self.storage`
(`/domovoy/plugins/storage/`, `/domovoy/core/services/storage/`,
`/docs/source/guides/storage.md`, `/tests/test_storage.py`). Optional history
persistence layers callback/reload/log histories onto the same storage core
(`/domovoy/core/services/history/`,
`/docs/source/guides/history-persistence.md`,
`/tests/test_history_persistence.py`).

Operational features such as callback history, reload history, health device,
watchdog, and metrics use these concepts to answer "what happened?" and "why did
my automation not fire?".

## Reusable app library and examples as product surface

The library under `/domovoy/library/` is productized reusable automation, not
just sample code. Users import classes and register them with their own config.
Tests in `/tests/test_library_apps.py` help preserve expected real-world
behavior.

The example gallery under `/examples/` is also part of the product: Sphinx
example pages literal-include those files and tests validate them. When changing
public APIs, run and update examples as part of the change.

## Agent/operator skills

The `/skills/` directory exposes Domovoy workflows to coding agents and
operators. It effectively makes app creation, CLI inspection, debugging, review,
callbacks, and mixin patterns a product surface. Keep these skills consistent
with `/domovoy/cli.py`, `/docs/source/guides/`, and current examples when
editing them.
