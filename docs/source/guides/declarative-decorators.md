# Declarative Decorator API

Domovoy apps can register callbacks with method decorators instead of (or in
addition to) imperative `initialize()` calls. The two styles coexist: use
decorators where the trigger is obvious from reading the class definition, and
fall back to the imperative API when logic gates which listeners to register.

## Quick Start

```python
from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.decorators import on_state, daily, on_event, every
from domovoy.applications.types import Interval
from dataclasses import dataclass

@dataclass
class GarageConfig(AppConfigBase):
    door_sensor: object  # EntityID from config

class Garage(AppBase[GarageConfig]):

    @on_state(lambda self: self.config.door_sensor, to="on", for_="5m")
    async def door_left_open(self, entity_id, new):
        await self.hass.notify("Garage door has been open for 5 minutes")

    @daily(time="22:30")
    async def nightly_check(self):
        self.log.info("Nightly check running")

    @on_event("zwave_js_value_notification")
    async def on_zwave(self, data):
        self.log.debug("Z-Wave event: {data}", data=data)

    @every("10m")
    async def poll(self):
        self.log.debug("Polling…")
```

Decorators are applied at class-definition time but the registrations happen
**after** `initialize()` returns, so `self.config`, `self.hass.entities`, and
all plugins are available in lambda arguments.

## Available Decorators

Import from `domovoy.applications.decorators`:

| Decorator                      | Equivalent imperative call                                   |
| ------------------------------ | ------------------------------------------------------------ |
| `@on_state(entity, ...)`       | `self.callbacks.listen_state(entity, self.method, ...)`      |
| `@on_attribute(entity, attr)`  | `self.callbacks.listen_attribute(entity, attr, self.method)` |
| `@on_event(events)`            | `self.callbacks.listen_event(events, self.method)`           |
| `@on_webhook(path)`            | `self.callbacks.listen_webhook(path, self.method)`           |
| `@daily(time=...)`             | `self.callbacks.run_daily(self.method, time=...)`            |
| `@run_once(time)`              | `self.callbacks.run_once(time, self.method)`                 |
| `@run_at(when)`                | `self.callbacks.run_at(self.method, when)`                   |
| `@run_in(interval)`            | `self.callbacks.run_in(interval, self.method)`               |
| `@hourly(start=...)`           | `self.callbacks.run_hourly(self.method, start=...)`          |
| `@minutely(start=...)`         | `self.callbacks.run_minutely(self.method, start=...)`        |
| `@secondly(start=...)`         | `self.callbacks.run_secondly(self.method, start=...)`        |
| `@every(interval, start=...)`  | `self.callbacks.run_every(interval, self.method, start=...)` |
| `@on_sun_event(event, delta=)` | `self.callbacks.run_daily_on_sun_event(self.method, event)`  |

## Filters and Rate Controls

All `listen_state` / `listen_attribute` kwargs pass through verbatim:

```python
from domovoy.applications.decorators import on_state
from domovoy.applications.types import Interval

class LightApp(AppBase[LightConfig]):

    # Fire only when sensor transitions TO "on" and stays ON for 5 minutes
    @on_state(lambda self: self.config.motion, to="on", for_=Interval(minutes=5))
    async def on_sustained_motion(self, new):
        await self.hass.services.light.turn_on(entity_id=self.config.lights)

    # Trailing-edge debounce: fire once 30s after the last matching event
    @on_state(lambda self: self.config.door, to="closed", debounce="30s")
    async def door_settled(self, new):
        self.log.info("Door is closed and stable")

    # Leading-edge throttle: at most once per hour
    @on_state(lambda self: self.config.switch, throttle=Interval(hours=1))
    async def switch_changed(self, old, new):
        self.log.info("Switch flipped: {old} -> {new}", old=old, new=new)
```

`debounce=`, `throttle=`, and `cooldown=` are mutually exclusive. Passing
two of them raises `ValueError` at **import time** (not at runtime), which
surfaces the mistake immediately.

## Config-Driven Entity IDs and Times

Pass a lambda (or any callable) to defer resolution until after
`initialize()`:

```python
class DoorApp(AppBase[DoorConfig]):

    # Entity from config (self.config available because resolution is deferred)
    @on_state(lambda self: self.config.door_sensor, to="on")
    async def on_door_open(self, new):
        pass

    # Time from config
    @daily(time=lambda self: self.config.alarm_time)
    async def morning_alarm(self):
        pass
```

Concrete (non-callable) values are also accepted when the entity or time is
known at class-definition time:

```python
from domovoy.plugins.hass.entity_id import EntityID

_DOOR = EntityID("binary_sensor.front_door")

class DoorApp(AppBase[DoorConfig]):

    @on_state(_DOOR, to="on")
    async def on_door_open(self, new):
        pass
```

## Stacked Decorators

A single method can have multiple decorators; each registers an independent
callback:

```python
class MultiTrigger(AppBase[EmptyAppConfig]):

    @on_event("motion_detected")
    @on_state(lambda self: self.hass.entities.binary_sensor.back_door, to="on")
    async def on_intrusion(self, **kwargs):
        self.log.warning("Intrusion alert!")
```

## Inheritance

Decorators respect the MRO. A child class that re-decorates a method shadows
the parent's version; a method inherited without re-decoration uses the parent's
decorator:

```python
class BaseMixin:
    @daily(time="07:00")
    async def morning(self):
        self.log.info("Good morning from base")

class ExtendedApp(BaseMixin, AppBase[EmptyAppConfig]):
    # morning() inherited and still registered as @daily("07:00")
    pass

class OverridingApp(BaseMixin, AppBase[EmptyAppConfig]):
    @daily(time="09:00")  # Shadows BaseMixin's "07:00"
    async def morning(self):
        self.log.info("Good morning (late)")
```

## Mixed Imperative and Declarative

The two styles coexist. Decorators register **in addition to** any imperative
calls in `initialize()` — there is no deduplication:

```python
class Mixed(AppBase[MixedConfig]):

    async def initialize(self) -> None:
        # Imperative registration: config-gated logic
        if self.config.enable_extra_listener:
            self.callbacks.listen_state(
                self.config.extra_entity,
                self.on_extra,
                to="unavailable",
            )

    @on_state(lambda self: self.config.primary_entity, to="on")
    async def on_primary(self, new):
        pass

    async def on_extra(self, new):
        pass
```

## Webhook Decorator

```python
from domovoy.applications.decorators import on_webhook
from domovoy.plugins.callbacks.webhook_auth import HmacSha256

class GithubApp(AppBase[GithubConfig]):

    @on_webhook(
        "push",
        auth=HmacSha256(secret=lambda self: self.config.webhook_secret),
        methods=["POST"],
    )
    async def on_push(self, body, data):
        self.log.info("Push from {repo}", repo=body.get("repository", {}).get("name"))
```

## Directly Calling Decorated Methods

Decorators do **not** wrap the function, so decorated methods remain
directly callable — useful in tests:

```python
def test_door_handler():
    app = MyApp(...)
    # Call directly without going through the registration machinery
    asyncio.run(app.door_left_open(entity_id=..., new="on"))
```

## Key Source Files

- `domovoy/applications/decorators.py`: all decorators and `_register_declarative_callbacks`
- `domovoy/core/engine/engine.py`: hook in `__initialize_app` (calls
  `_register_declarative_callbacks` after `initialize()` returns and before
  `register_all_callbacks`)
- `tests/test_declarative_decorators.py`: full test suite
