# Testing Apps

`domovoy.testing` runs a Domovoy app in-process with fake Home Assistant,
deterministic time, real callback registration, and real plugin construction.
It is intended for app tests that should prove behavior without connecting to a
live Home Assistant instance.

## Basic Use

```python
from domovoy.applications import AppBase, EmptyAppConfig
from domovoy.applications.types import Interval
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
from domovoy.testing import TestHarness

motion = get_type_instance_for_entity_id("binary_sensor.motion")
light = get_type_instance_for_entity_id("light.kitchen")


class MotionApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        self.callbacks.listen_state(motion, self.on_motion, to="on")

    async def on_motion(self) -> None:
        await self.hass.services.light.turn_on(entity_id=light)


async def test_motion_turns_on_light() -> None:
    async with TestHarness(MotionApp) as harness:
        await harness.inject_state(motion, "off")
        await harness.inject_state(motion, "on")

        harness.service_calls.assert_called_with("light.turn_on", entity_id=light)
```

The harness mirrors the engine lifecycle: plugins are prepared, declarative
ServEnt descriptors are created before `initialize()`, app status is set to
`RUNNING`, callbacks are registered through the real callback register, and
decorator callbacks are registered after `initialize()`.

## Harness API

| API                                | Purpose                                                                 |
| ---------------------------------- | ----------------------------------------------------------------------- |
| `await harness.inject_state(...)`  | Update the fake HA cache, publish `state_changed`, then drain callbacks |
| `await harness.advance_time(...)`  | Move fake time forward and fire due timers in deterministic order       |
| `await harness.settle()`           | Drain harness-owned async callback tasks without real sleeping          |
| `await harness.press_button(name)` | Publish the matching ServEnt button event                               |
| `harness.service_calls`            | Ordered service-call recorder with subset assertions                    |
| `harness.hass_core`                | Fake HA core for cache inspection and canned responses                  |
| `harness.clock.now`                | Current fake, timezone-aware datetime                                   |

`advance_time()` runs cascades in order. If a callback schedules another timer
inside the advanced window, that new timer fires before `advance_time()` returns.
Callbacks awaiting `self.time.sleep_for()` are also resumed by the fake clock.

## Service Assertions

`harness.service_calls` records calls in order as `ServiceCall` objects:

```python
harness.service_calls.assert_called_with(
    "light.turn_on",
    entity_id=light,
    brightness_pct=40,
)
assert harness.service_calls.last.name == "light.turn_on"
harness.service_calls.assert_never_called("light.turn_off")
```

`assert_called_with()` uses subset matching on keyword data, so tests can assert
only the fields that matter.

## Initial State

Use `initial_states` when an app reads Home Assistant state during
`initialize()`:

```python
async with TestHarness(
    MyApp,
    config,
    initial_states=[
        (motion, "off", {}),
        (light, "off", {"friendly_name": "Kitchen"}),
    ],
) as harness:
    ...
```

Initial states seed the fake cache without publishing events. Later
`inject_state()` calls publish the same per-entity and global `state_changed`
events that app listeners receive in production.

## Loading Registered Apps

For app files that call `register_app()` at import time, use
`TestHarness.from_module()` or `collect_registrations()`:

```python
harness = TestHarness.from_module("/path/to/apps/lighting_apps.py")
async with harness:
    ...
```

This uses the same collect-only registration path as `domovoy validate`: the
module is imported, registrations are captured, and no engine or Home Assistant
connection is started.

## What Is Fake

| Surface             | Behavior                                                               |
| ------------------- | ---------------------------------------------------------------------- |
| Home Assistant core | In-memory entity cache, event bus, service-call recorder, canned reads |
| Time                | Fake clock for callback timers, `self.time.now()`, and `sleep_for()`   |
| ServEnts            | Real plugin wrappers with fake entity creation and state updates       |
| Storage             | Real `StorageCore` against a temporary SQLite database                 |
| HTTP and notify     | Recording stubs with configurable HTTP responses                       |
| LLM and MQTT        | Disabled the same way as an unconfigured engine                        |

The harness does not emulate Home Assistant business logic. Tests should inject
state changes that the app needs to observe and assert the Domovoy-side effects.
