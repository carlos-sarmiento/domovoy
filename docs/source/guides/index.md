# Guides

This section provides in-depth guides for using Domovoy's features.

## App Library

| Guide                     | Description                                                                            |
| ------------------------- | -------------------------------------------------------------------------------------- |
| [App Library](library.md) | Ready-to-use automation apps (motion light, door alerts, leak alerts, battery monitor) |

## Plugin Guides

| Guide                                                 | Description                                      |
| ----------------------------------------------------- | ------------------------------------------------ |
| [Callbacks](callbacks.md)                             | Scheduling tasks and listening to events         |
| [Declarative Decorators](declarative-decorators.md)   | `@on_state`, `@daily`, `@on_event`, and friends  |
| [Inter-App Communication](inter-app-communication.md) | Local event bus and live app handles             |
| [Entity Groups](entity-groups.md)                     | Aggregate reads and edge-triggered listeners     |
| [Background Tasks](background-tasks.md)               | App-scoped tasks and isolated gather             |
| [Home Assistant Integration](hass.md)                 | Interacting with entities and services           |
| [ServEnts](servents.md)                               | Creating Home Assistant entities from Python     |
| [Webhooks](webhooks.md)                               | Receiving HTTP webhooks from external services   |
| [Outbound HTTP](http.md)                              | Typed, retrying HTTP requests to external APIs   |
| [Notifications](notify.md)                            | HA-independent push via ntfy/Telegram/Pushover   |
| [MQTT](mqtt.md)                                       | Subscribe/publish on an MQTT broker directly     |
| [LLM Helper](llm.md)                                  | Prompt LLMs and extract structured data          |
| [Persistent Storage](storage.md)                      | Durable per-app key-value store and time-series  |
| [Persistent Run/Log History](history-persistence.md)  | Opt-in durable callback/reload/log history       |
| [Web API](web-api.md)                                 | GraphQL API for monitoring and control           |
| [App-Failure Notifications](notifications.md)         | Push HA notifications when an app fails          |
| [Domovoy Health Device](health-device.md)             | Built-in engine health sensors in HA             |
| [Watchdog](watchdog.md)                               | Auto-restart failed apps with backoff            |
| [Loop Monitor](loop-monitor.md)                       | Alert on app code that blocks the event loop     |
| [State Management](state-management.md)               | Working with entity states                       |
| [State Machine](state-machine.md)                     | FSM helper with hooks and timed auto-transitions |

## Development Guides

| Guide                                      | Description                                                          |
| ------------------------------------------ | -------------------------------------------------------------------- |
| [Doctor](doctor.md)                        | Environment and connectivity diagnostics                             |
| [Validate](validate.md)                    | Offline pre-flight check for config and apps                         |
| [Testing Apps](testing.md)                 | In-process app harness with fake HA and deterministic time           |
| [Dry-Run Mode](dry-run.md)                 | Run with real reads but suppressed writes                            |
| [Operations CLI](ops-cli.md)               | `domovoy status / logs / restart / reload` — inspect a live instance |
| [App Sync](app-sync.md)                    | Follow a Git branch of the apps checkout, with checked deploys       |
| [Backup and Restore](backup-restore.md)    | `domovoy backup / restore` — archive operational state offline       |
| [Async Console](shell.md)                  | Attach a live Python REPL to a running engine                        |
| [Type Stubs](type-stubs.md)                | Auto-generated types for entities and services                       |
| [Hot Reload](hot-reload.md)                | Development workflow with automatic reloading                        |
| [Mixins](mixins.md)                        | Sharing code between apps                                            |
| [Web Dashboard Mixin](web-dashboard.md)    | Edit app settings and read logs in a browser                         |
| [Installing Dependencies](requirements.md) | Adding Python packages for your apps                                 |

## Quick Reference

Common app APIs at a glance.

### Available Plugins

Every app has access to these plugins via `self`:

```python
class MyApp(AppBase[MyAppConfig]):
    async def initialize(self) -> None:
        # Home Assistant integration
        state = self.hass.get_state(entity_id)
        await self.hass.services.light.turn_on(entity_id=light)

        # Scheduling and events
        self.callbacks.run_daily(self.my_callback, "08:00:00")
        self.callbacks.listen_state(entity_id, self.on_change)

        # Create HA entities
        sensor = await self.servents.create_sensor("my_sensor", "My Sensor")

        # Outbound HTTP (typed, retrying)
        status = await self.http.get_json(url, into=MyStatus)

        # LLM helper (complete + structured extraction)
        summary = await self.llm.complete("Summarise: " + long_text)
        invoice = await self.llm.extract(raw_text, into=InvoiceDataclass)

        # Persistent storage (durable KV + time-series)
        run_count = await self.storage.get("run_count", default=0)
        await self.storage.set("run_count", run_count + 1)

        # Logging
        self.log.info("App initialized")

        # Utilities
        value = self.utils.parse_float(some_string)
        now = self.time.now()

        # App control
        app_name = self.meta.get_app_name()
```

### Callback Patterns

```python
# State changes
self.callbacks.listen_state(entity_id, callback)

# Events
self.callbacks.listen_event("my_event", callback)

# Scheduling
self.callbacks.run_daily(callback, "08:00:00")
self.callbacks.run_in(Interval(minutes=5), callback)
self.callbacks.run_daily_on_sun_event(callback, "sunset")
```

### Service Calls

```python
# Typed service calls (recommended)
await self.hass.services.light.turn_on(entity_id=light, brightness=255)
await self.hass.services.switch.turn_off(entity_id=switch)

# Generic service call
await self.hass.call_service("notify.mobile_app", message="Hello")
```
