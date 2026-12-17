# Home Assistant Integration Guide

The hass plugin provides full integration with Home Assistant.

## Reading Entity State

The subsections below expand on this topic.

### Get Raw State Value

```python
# Get the current state value (typed based on entity domain)
state = self.hass.get_state(entity_id)
# Returns: "on", "off", 23.5, etc. (auto-parsed by domain)

# Get raw unparsed state value (always returns the primitive value)
raw_state = self.hass.get_state_raw(entity_id)
# Returns: PrimitiveHassValue (str, int, float, or bool)
```

### Get Typed State

```python
# For entities with typed state values
from domovoy.plugins.hass.domains import SensorEntity

sensor: SensorEntity = entities.sensor.temperature
typed_value = self.hass.get_typed_state(sensor)
# Returns appropriate type based on entity
```

### Get Full State Object

```python
# Get complete state with attributes
entity_state = self.hass.get_full_state(entity_id)

# Access properties
state = entity_state.state           # "on"
brightness = entity_state.attributes.get("brightness")  # 255
last_changed = entity_state.last_changed  # datetime
last_updated = entity_state.last_updated  # datetime
```

## Calling Services

The subsections below expand on this topic.

### Typed Service Calls (Recommended)

Use auto-generated typed service stubs for IDE autocomplete and type checking.

:::{note} Typed service stubs require configuring the `domovoy-typing` package.
See the [Type Stubs Configuration](type-stubs.md) guide for setup instructions.
:::

```python
# Light services
await self.hass.services.light.turn_on(
    entity_id=light,
    brightness=255,
    color_temp=300,
)
await self.hass.services.light.turn_off(entity_id=light)

# Switch services
await self.hass.services.switch.turn_on(entity_id=switch)
await self.hass.services.switch.toggle(entity_id=switch)

# Climate services
await self.hass.services.climate.set_temperature(
    entity_id=thermostat,
    temperature=72,
)

# Generic homeassistant domain
await self.hass.services.homeassistant.turn_on(entity_id=entity)
await self.hass.services.homeassistant.turn_off(entity_id=entity)
await self.hass.services.homeassistant.toggle(entity_id=entity)
```

### Generic Service Call

For services without typed stubs:

```python
# Basic call
await self.hass.call_service(
    "notify.mobile_app_phone",
    message="Hello World",
    title="Notification",
)

# With return response
response = await self.hass.call_service(
    "weather.get_forecasts",
    entity_id=weather_entity,
    type="hourly",
    return_response=True,
)
```

## Service Targets: Areas, Floors, Devices, and Labels

Home Assistant's service call system can target not just individual entities but
whole **areas**, **floors**, **devices**, and **labels** — just like the HA UI
does with the `target:` block in YAML automations. Domovoy forwards these
targets to HA, which expands them server-side.

Pass any combination of `area_id`, `floor_id`, `device_id`, or `label_id`
alongside the normal `entity_id` (or on their own):

```python
# Turn off every light in the basement
await self.hass.call_service("light.turn_off", area_id="basement")

# Turn on all lights on the first floor
await self.hass.call_service("light.turn_on", floor_id="first_floor", brightness=200)

# Control a specific device
await self.hass.call_service("switch.turn_off", device_id="dev_abc123")

# Target everything labelled "exterior"
await self.hass.call_service("switch.turn_on", label_id="exterior")

# Combine entity_id and area_id in one call
await self.hass.call_service(
    "light.turn_on",
    entity_id=self.hass.entities.light.kitchen,
    area_id="living_room",
    brightness=150,
)

# Target multiple areas
await self.hass.call_service("light.turn_off", area_id=["basement", "kitchen"])
```

Area, floor, and label arguments accept **registry objects** returned by
`self.hass.registry.*` as well as plain strings:

```python
basement = self.hass.registry.area("Basement")   # Area object
await self.hass.call_service("light.turn_off", area_id=basement)

floor = self.hass.registry.floor("Ground Floor")  # Floor object
await self.hass.call_service("light.turn_on", floor_id=floor)

label = self.hass.registry.label("critical")      # Label object
await self.hass.call_service("switch.turn_off", label_id=label)
```

Area and floor arguments also resolve by **name** (case-insensitive), not just
registry id:

```python
# These are equivalent when "Basement" maps to id "basement"
await self.hass.call_service("light.turn_off", area_id="Basement")
await self.hass.call_service("light.turn_off", area_id="basement")
```

When `area_id`, `floor_id`, `device_id`, or `label_id` are not found in the
cached registry, a warning is logged (like `warn_if_entity_doesnt_exists`) and
the call is forwarded to HA unchanged — letting HA report the error.

### Typed service stubs with target selectors

When HA's service schema declares that a service accepts area/floor/device/label
selectors, the typed stub generator emits those as optional parameters:

```python
# Typed stub — full IDE autocomplete including target selectors
await self.hass.services.light.turn_on(
    entity_id=light,
    area_id="basement",
    brightness=255,
)
```

## Automation Triggers

`listen_trigger` subscribes to Home Assistant's automation trigger system —
HA evaluates the trigger server-side (state stability, numeric thresholds, zone
enter/leave, time patterns, etc.) and calls your callback when it fires.

### Typed trigger builders

Import trigger builders from `domovoy.plugins.hass.triggers` to get full IDE
completion and validation instead of hand-writing platform dicts:

```python
from domovoy.applications.types import Interval
from domovoy.plugins.hass.triggers import (
    StateTrigger,
    NumericStateTrigger,
    TimeTrigger,
    TimePatternTrigger,
    SunTrigger,
    ZoneTrigger,
    TemplateTrigger,
    MqttTrigger,
    EventTrigger,
    DeviceTrigger,
)

async def initialize(self) -> None:
    # State trigger — fire when motion sensor turns on for 30 s
    await self.hass.listen_trigger(
        StateTrigger(entity_id="binary_sensor.motion", to="on", for_=Interval(seconds=30)),
        self.on_motion,
    )

    # NumericState trigger — fire when temperature exceeds 28 °C
    await self.hass.listen_trigger(
        NumericStateTrigger(entity_id="sensor.temperature", above=28.0),
        self.on_hot,
    )

    # Time trigger — fire at 07:00 every day
    await self.hass.listen_trigger(
        TimeTrigger(at="07:00"),
        self.good_morning,
    )

    # TimePattern trigger — fire every 5 minutes
    await self.hass.listen_trigger(
        TimePatternTrigger(minutes="/5"),
        self.on_tick,
    )

    # Sun trigger — fire 30 minutes before sunset
    await self.hass.listen_trigger(
        SunTrigger(event="sunset", offset=Interval(minutes=-30)),
        self.on_dusk,
    )

    # Zone trigger — fire when a person arrives home
    await self.hass.listen_trigger(
        ZoneTrigger(entity_id="person.carlos", zone="zone.home", event="enter"),
        self.on_arrive,
    )

    # Template trigger — fire when power exceeds 1 kW
    await self.hass.listen_trigger(
        TemplateTrigger("{{ states('sensor.power') | float > 1000 }}"),
        self.on_high_power,
    )

    # MQTT trigger — fire on a specific Zigbee2MQTT action
    await self.hass.listen_trigger(
        MqttTrigger(topic="zigbee2mqtt/button/action", payload="single"),
        self.on_button,
    )

    # Event trigger — fire on a ZHA event from a specific device
    await self.hass.listen_trigger(
        EventTrigger(event_type="zha_event", event_data={"device_ieee": "aa:bb:cc:dd"}),
        self.on_zha,
    )

    # Device trigger — fire on a device automation (use the HA UI to find IDs)
    await self.hass.listen_trigger(
        DeviceTrigger(device_id="abc123", domain="zha", type="action", subtype="single"),
        self.on_device,
    )

async def on_motion(self) -> None:
    self.log.info("Motion detected for 30 seconds")
```

Each builder is a **frozen dataclass** that validates its arguments at
construction time (e.g. `NumericStateTrigger` raises `ValueError` if neither
`above` nor `below` is provided; `SunTrigger` rejects event names other than
`"sunrise"` / `"sunset"`). The `for_` and `offset` parameters accept
`Interval`, `datetime.timedelta`, or a parseable string (`"5m"`, `"90s"`).

### Raw dict (escape hatch)

`listen_trigger` still accepts a plain dict when you need a platform not yet
covered by a builder, or when pasting trigger config directly from the HA
automation editor:

```python
async def initialize(self) -> None:
    trigger_config = {
        "platform": "state",
        "entity_id": "binary_sensor.motion",
        "to": "on",
        "for": {"seconds": 30},
    }

    await self.hass.listen_trigger(trigger_config, self.on_motion)
```

### Available builders

| Builder               | HA platform     | Notes                                        |
| --------------------- | --------------- | -------------------------------------------- |
| `StateTrigger`        | `state`         | `to`, `from_`, `for_`, `attribute`, `not_to` |
| `NumericStateTrigger` | `numeric_state` | Requires `above` and/or `below`; `for_`      |
| `TimeTrigger`         | `time`          | `at` accepts string, EntityID, or list       |
| `TimePatternTrigger`  | `time_pattern`  | `hours`, `minutes`, `seconds` (cron-like)    |
| `SunTrigger`          | `sun`           | `event="sunrise"/"sunset"`, `offset`         |
| `ZoneTrigger`         | `zone`          | `entity_id`, `zone`, `event="enter"/"leave"` |
| `TemplateTrigger`     | `template`      | `value_template` (Jinja2), `for_`            |
| `MqttTrigger`         | `mqtt`          | `topic`, `payload`, `encoding`, `qos`        |
| `EventTrigger`        | `event`         | `event_type` (str or list), `event_data`     |
| `DeviceTrigger`       | `device`        | `device_id`, `domain`, `type`, `subtype`     |

## Firing Events

Send custom events to the Home Assistant event bus:

```python
await self.hass.fire_event(
    "my_custom_event",
    {"action": "triggered", "source": "domovoy"},
)
```

## Mobile Notifications

`self.hass.notify(service)` returns a `MobileNotifier` bound to a specific HA
notify service — typically one of the companion-app targets such as
`mobile_app_carlos_phone`. It provides two methods: `send()` for
fire-and-forget pushes and `ask()` for awaitable actionable notifications.

### Fire-and-forget: `send()`

```python
notifier = self.hass.notify("mobile_app_carlos_phone")

# Plain message
await notifier.send("Garage door opened")

# With title and tag (tag groups/replaces notifications)
await notifier.send("Doorbell", title="Front door", tag="doorbell")

# Image attachment (e.g. camera snapshot)
await notifier.send(
    "Motion detected",
    image="/api/camera_proxy/camera.front_door",
    tag="motion",
)

# Critical alert — overrides silent mode on iOS; high-priority on Android
await notifier.send("Smoke alarm!", title="ALERT", critical=True)
```

You can pass additional keys via `**extra`; they are forwarded as-is inside the
notification `data` dict (useful for platform-specific fields Domovoy does not
model):

```python
await notifier.send("Update available", channel="updates", color="#ff0000")
```

### Awaitable choice: `ask()`

`ask()` sends an actionable notification and suspends the coroutine until the
user taps one of the action buttons — or the optional timeout elapses.

```python
from domovoy.applications.types import Interval

notifier = self.hass.notify("mobile_app_carlos_phone")

choice = await notifier.ask(
    "Garage left open for 10 minutes",
    actions=["Close it", "Ignore"],
    timeout=Interval(minutes=5),
)
if choice == "Close it":
    await self.hass.services.cover.close_cover(entity_id=garage)
```

**How it works:**

1. A unique correlation prefix is generated for this specific `ask()` call.
2. A `mobile_app_notification_action` event listener is registered *before* the
   notification is sent, so no race window exists.
3. The notification is sent via `notify.<service>` with an `actions` list whose
   internal identifiers embed the correlation prefix.
4. The coroutine suspends until an action event arrives whose identifier matches
   this prefix (events from other notifications or concurrent `ask()` calls are
   silently ignored).
5. The listener is always cancelled in a `finally` block — whether the user
   responded, the timeout elapsed, or the coroutine was cancelled.

**Return value:** The exact label string the user tapped (e.g. `"Close it"`),
or `None` if the `timeout` elapsed before any action was received.

**Concurrent `ask()` calls are safe:** each call uses a UUID-based prefix so
multiple outstanding questions from the same app (or different apps) never
cross-talk.

```python
# Two concurrent asks — they resolve independently
garage_task = asyncio.create_task(
    notifier.ask("Garage open?", actions=["Close", "Ignore"], timeout=Interval(minutes=5))
)
door_task = asyncio.create_task(
    notifier.ask("Front door unlocked?", actions=["Lock", "Leave"], timeout=Interval(minutes=2))
)
garage_choice, door_choice = await asyncio.gather(garage_task, door_task)
```

### Service name normalisation

`self.hass.notify()` accepts either the full service name or just the suffix:

```python
# These are equivalent
notifier = self.hass.notify("notify.mobile_app_phone")
notifier = self.hass.notify("mobile_app_phone")
```

### Notification raises

`notify()` raises `DomovoyHassNotEnabledError` when HA is not configured, the
same as any other `self.hass.*` call. Guard it with `self.hass.is_enabled()` if
your app runs without HA.

## Waiting for State

Wait asynchronously for an entity to reach a specific state:

```python
from domovoy.applications.types import Interval

# Wait for light to turn on (with timeout)
await self.hass.wait_for_state_to_be(
    entity_id=light,
    states=["on"],
    timeout=Interval(seconds=30),
)

# Wait for light to be on for at least 5 seconds
await self.hass.wait_for_state_to_be(
    entity_id=light,
    states=["on"],
    duration=Interval(seconds=5),
    timeout=Interval(minutes=1),
)
```

## Finding Entities

The subsections below expand on this topic.

### Get All Entities

```python
# Get all entity IDs
all_ids = self.hass.get_all_entity_ids()

# Get all entity state objects
all_entities = self.hass.get_all_entities()
```

### Search by Attribute

```python
# Find entities with a specific attribute value
lights = self.hass.get_entity_id_by_attribute("device_class", "light")

# Find entities that have an attribute (any value)
lockouts = self.hass.get_entity_id_by_attribute("is_pool_lockout_switch", None)
```

## Registry Access (Areas, Floors, Labels, Devices, Entities)

Home Assistant organizes an instance into **areas** (rooms), **floors**,
**labels** (cross-cutting tags), and links entities to physical **devices**.
That structure lives in HA's *registries*, which are separate from the entity
state cache. The `self.hass.registry` accessor exposes cached, typed snapshots
of those registries plus expansion helpers so you can say "every light in the
basement" without hardcoding entity lists.

The snapshots are cached in `HassCore` beside the state cache: primed on
connect, refreshed automatically when HA fires `*_registry_updated` events, and
re-fetched after a reconnect. Reads never hit the network.

### Expanding areas, floors, labels, and devices into entities

```python
# Every light in the basement (returns typed EntityIDs)
lights = self.hass.registry.entities(area="basement", domain="light")

# Every entity on the ground floor
downstairs = self.hass.registry.entities(floor="ground")

# Everything labelled "critical" (direct label or inherited from its device)
flagged = self.hass.registry.entities(label="critical")

# Every entity belonging to a device
device_entities = self.hass.registry.entities(device="dev_abc123")

# Filters combine with AND
kitchen_switches = self.hass.registry.entities(area="kitchen", domain="switch")

# Convenience wrappers
self.hass.registry.entities_in_area("basement")
self.hass.registry.entities_in_area("basement", domain="light")
self.hass.registry.entities_with_label("exterior")
```

Area/floor/label arguments accept either the registry id or a
case-insensitive name/alias, so `area="Basement"` and `area="basement"` both
work. An entity belongs to an area/label either directly (its own registry
entry) or via its device, matching HA's own inheritance rules. A filter that
resolves to nothing yields an empty list rather than raising.

### Listing and looking up registry items

```python
# Whole-registry listings (typed dataclasses)
areas = self.hass.registry.areas()      # list[Area]
floors = self.hass.registry.floors()    # list[Floor]
labels = self.hass.registry.labels()    # list[Label]
devices = self.hass.registry.all_devices()   # list[Device]
entries = self.hass.registry.all_entities()  # list[EntityRegistryEntry]

# Single-item lookups (return None if not found)
area = self.hass.registry.area("Basement")       # by id, name, or alias
floor = self.hass.registry.floor("downstairs")
label = self.hass.registry.label("critical")
device = self.hass.registry.device("dev_abc123") # by device id
entry = self.hass.registry.entity("light.kitchen")

# Floor -> areas, area -> devices
areas = self.hass.registry.areas_on_floor("downstairs")
devices = self.hass.registry.devices_in_area("basement")
devices = self.hass.registry.devices(label="exterior")
```

### Inspecting registry entries

The typed dataclasses expose the organizational metadata that the state cache
does not carry:

```python
entry = self.hass.registry.entity("light.kitchen")
entry.entity_id      # typed EntityID
entry.area_id        # area assignment (may be None -> inherited from device)
entry.device_id      # linked device id
entry.labels         # list[str] of label ids
entry.unique_id      # integration unique id
entry.platform       # e.g. "hue", "mqtt"
entry.is_hidden      # hidden_by is set
entry.is_disabled    # disabled_by is set

device = self.hass.registry.device(entry.device_id)
device.display_name  # name_by_user or name
device.manufacturer, device.model, device.sw_version
device.area_id, device.labels
```

Every `registry.*` method raises `DomovoyHassNotEnabledError` when Home
Assistant is not configured.

## Entity ID Typing

Entity IDs are typed objects for type safety:

```python
from domovoy.plugins.hass.types import EntityID
from domovoy.plugins.hass.domains import LightEntity, SwitchEntity

# In config
@dataclass
class MyAppConfig(AppConfigBase):
    light: LightEntity
    switch: SwitchEntity
    generic: EntityID  # Any entity type
```

When configured with `domovoy-typing`, Domovoy generates typed stubs for your
specific entities.

:::{note} Typed entity stubs require configuring the `domovoy-typing` package.
See the [Type Stubs Configuration](type-stubs.md) guide for setup instructions.
Without this configuration, the imports below will not work. :::

```python
# Auto-generated entities module (requires domovoy-typing setup)
from domovoy_typing.entities import entities

# Access entities with full typing
light = entities.light.living_room
sensor = entities.sensor.temperature
switch = entities.switch.pool_pump
```

## Development Helpers

The helper sections below cover development-time utilities.

### Validate Entity Exists

Check for typos during development:

```python
async def initialize(self) -> None:
    # Logs warning if entity doesn't exist
    self.hass.warn_if_entity_doesnt_exists(self.config.entity_id)
    self.hass.warn_if_entity_doesnt_exists([entity_a, entity_b])
```

### Search Related Entities

Find related entities/devices:

```python
# Find all entities related to a device
related = await self.hass.search_related("device", device_id)
```

## Advanced: Raw Commands

For unsupported operations, send raw WebSocket commands:

```python
result = await self.hass.send_raw_command(
    "config/entity_registry/update",
    {
        "entity_id": str(entity_id),
        "icon": "mdi:lightbulb",
    },
)
```

## Best Practices

The recommendations below summarize reliable usage patterns.

### Always Use await for Service Calls

```python
# Good
await self.hass.services.light.turn_on(entity_id=light)

# Bad - fire and forget (may not complete)
self.hass.services.light.turn_on(entity_id=light)  # Missing await!
```

### Cache State Locally When Needed

```python
async def initialize(self) -> None:
    # State is cached by Domovoy and updated via WebSocket
    # Safe to call frequently
    state = self.hass.get_state(entity_id)
```

### Use Typed Entities in Config

```python
from domovoy.plugins.hass.domains import LightEntity, SwitchEntity

@dataclass
class MyAppConfig(AppConfigBase):
    # Type-safe entity references
    main_light: LightEntity
    backup_light: LightEntity
    power_switch: SwitchEntity
```

## Recorder History and Long-Term Statistics

Domovoy wraps the HA recorder WebSocket commands so apps can query the past
without resorting to `send_raw_command`.

### State History (`get_history`)

`get_history` returns per-entity lists of `HistoricalState` objects — one entry
per state transition recorded by the HA recorder.

```python
import datetime
from domovoy.plugins.hass.history import HistoricalState

async def initialize(self) -> None:
    # Query the last 24 hours of temperature history.
    history = await self.hass.get_history(
        self.hass.entities.sensor.outdoor_temp,
        last=Interval(hours=24),
    )
    for hs in history.get("sensor.outdoor_temp", []):
        self.log.info(
            "State {state} at {ts}",
            state=hs.state,
            ts=hs.last_changed.isoformat(),
        )
```

Key parameters:

| Parameter                  | Default | Notes                                                        |
| -------------------------- | ------- | ------------------------------------------------------------ |
| `entity_ids`               | —       | Single `EntityID` or list.                                   |
| `start`                    | —       | UTC-aware `datetime`. Mutually exclusive with `last`.        |
| `last`                     | —       | `Interval` offset from now. Mutually exclusive with `start`. |
| `end`                      | `None`  | UTC-aware `datetime`. Defaults to now.                       |
| `minimal`                  | `True`  | Omit attribute data from each record (smaller payload).      |
| `significant_changes_only` | `False` | Only include transitions HA considers significant.           |

Return type: `dict[str, list[HistoricalState]]` keyed by entity_id string.

`HistoricalState` fields:

| Field          | Type                | Description                                  |
| -------------- | ------------------- | -------------------------------------------- |
| `state`        | `str`               | State value at `last_changed`.               |
| `last_changed` | `datetime.datetime` | When the state changed (UTC-aware).          |
| `last_updated` | `datetime.datetime` | When state or attributes last updated (UTC). |
| `attributes`   | `dict[str, Any]`    | Full attributes (only when `minimal=False`). |
| `context`      | `dict[str, Any]`    | HA context (only when `minimal=False`).      |

### Long-Term Statistics (`get_statistics`)

`get_statistics` returns pre-aggregated buckets from the HA long-term statistics
recorder — ideal for energy data, temperature averages, or any `state_class:
total_increasing` / `measurement` sensor.

```python
from domovoy.plugins.hass.history import StatRow

async def initialize(self) -> None:
    stats = await self.hass.get_statistics(
        "sensor.energy_consumed",
        period="hour",
        start=datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=7),
        units={"energy": "kWh"},
    )
    for row in stats.get("sensor.energy_consumed", []):
        self.log.info(
            "Hour starting {start}: sum={sum} kWh",
            start=row.start.isoformat(),
            sum=row.sum,
        )
```

`period` must be one of `"5minute"`, `"hour"`, `"day"`, `"week"`, or `"month"`.

Return type: `dict[str, list[StatRow]]` keyed by statistic id string.

`StatRow` fields:

| Field    | Type                       | Description                                        |
| -------- | -------------------------- | -------------------------------------------------- |
| `start`  | `datetime.datetime`        | Bucket start (UTC-aware).                          |
| `end`    | `datetime.datetime | None` | Bucket end (UTC-aware); `None` on older HA.        |
| `mean`   | `float | None`             | Average over the bucket.                           |
| `min`    | `float | None`             | Minimum value.                                     |
| `max`    | `float | None`             | Maximum value.                                     |
| `sum`    | `float | None`             | Running total (energy / pulse counters).           |
| `state`  | `float | None`             | Last-known numeric state at bucket end.            |
| `change` | `float | None`             | Delta between first and last sample in the bucket. |

### Statistics Metadata (`get_statistics_metadata`)

`get_statistics_metadata` describes which statistic series HA has stored.
Useful for discovering available energy or sensor statistics before querying.

```python
from domovoy.plugins.hass.history import StatisticMetadata

async def initialize(self) -> None:
    # All known series
    meta = await self.hass.get_statistics_metadata()
    energy_series = [m for m in meta if m.has_sum]

    # Filter to specific ids
    meta = await self.hass.get_statistics_metadata("sensor.energy_consumed")
    if meta and meta[0].unit_of_measurement == "kWh":
        self.log.info("Energy sensor is in kWh")
```

`StatisticMetadata` fields:

| Field                 | Type         | Description                                          |
| --------------------- | ------------ | ---------------------------------------------------- |
| `statistic_id`        | `str`        | Full id (entity_id or custom id).                    |
| `name`                | `str | None` | Display name.                                        |
| `source`              | `str`        | Integration owning the series (e.g. `"recorder"`).   |
| `unit_of_measurement` | `str | None` | Unit as stored by HA recorder.                       |
| `has_mean`            | `bool`       | Whether mean/min/max are tracked.                    |
| `has_sum`             | `bool`       | Whether a running sum is tracked (energy, water, …). |

### Error Handling for History/Statistics

When HA returns a command error (e.g. recorder not running, unknown entity),
`HassHistoryError` is raised. It carries the `command` name and `context`
(the entity/statistic ids that were queried):

```python
from domovoy.plugins.hass.exceptions import HassHistoryError

try:
    history = await self.hass.get_history(entity, start=start)
except HassHistoryError as exc:
    self.log.warning(
        "Recorder query failed: {command} — {context}: {exc}",
        command=exc.command,
        context=exc.context,
        exc=exc,
    )
```

An empty result (`{}` / `[]`) is not an error — it means no data exists in the
requested window.

## Template Rendering

Render Jinja2 templates using Home Assistant's template engine — useful for
reusing expressions already proven in HA's Developer Tools, or when porting
HA-native automations without reimplementing the logic in Python.

### One-Shot Rendering (`render_template`)

```python
value = await self.hass.render_template(
    "{{ states('sensor.outdoor_temp') | float }}"
)

count = await self.hass.render_template(
    "{{ expand('group.all_lights') | selectattr('state','eq','on') | list | count }}"
)
```

Under the hood this subscribes to HA's `render_template` WebSocket command,
takes the first rendered result, and immediately unsubscribes — HA has no
one-shot template command, only the subscription form.

Optional template variables can be passed as a dict:

```python
value = await self.hass.render_template(
    "{{ is_state(light, 'on') }}",
    variables={"light": "light.kitchen"},
)
```

### Template Subscriptions (`listen_template`)

Subscribe to re-renders: the callback fires each time the template's result
changes because one of its dependencies (entities it references) changed.

```python
async def initialize(self) -> None:
    await self.hass.listen_template(
        "{{ expand('group.all_lights') | selectattr('state','eq','on') | list | count }}",
        self.on_light_count_changed,
    )

async def on_light_count_changed(self, result) -> None:
    self.log.info("Lights on: {count}", count=result)
```

The callback receives the rendered result value as its first argument. Extra
positional/keyword arguments after `variables` are forwarded to the callback.
The subscription is routed through the normal callbacks machinery, so
instrumentation and cleanup on app termination/hot-reload are inherited.
`listen_template` returns a subscription ID string.

### Template listener raises

- `DomovoyHassNotEnabledError` — HA is not configured (both methods).

## HA Core Config

`get_ha_config()` returns Home Assistant's own core configuration — location,
units, timezone, version — so apps have one source of truth instead of
duplicating the home's coordinates in Domovoy's config:

```python
cfg = self.hass.get_ha_config()

self.log.info(
    "HA {version} at ({lat}, {lon}), elevation {elev}m, tz={tz}, units={units}",
    version=cfg.version,
    lat=cfg.latitude,
    lon=cfg.longitude,
    elev=cfg.elevation,
    tz=cfg.time_zone,
    units=cfg.unit_system,
)

if cfg.unit_system == "us_customary":
    threshold = 77.0   # °F
else:
    threshold = 25.0   # °C
```

### `HaCoreConfig` fields

| Field           | Type           | Description                                            |
| --------------- | -------------- | ------------------------------------------------------ |
| `latitude`      | `float`        | Home latitude in degrees                               |
| `longitude`     | `float`        | Home longitude in degrees                              |
| `elevation`     | `int`          | Elevation in meters above sea level                    |
| `unit_system`   | `str`          | `"metric"` or `"us_customary"` (normalized)            |
| `time_zone`     | `str`          | IANA timezone name (e.g. `"America/New_York"`)         |
| `version`       | `str`          | Home Assistant version string                          |
| `location_name` | `str \| None`  | Friendly location name (e.g. `"Home"`)                 |
| `currency`      | `str \| None`  | Currency code (e.g. `"USD"`)                           |
| `country`       | `str \| None`  | ISO 3166-1 alpha-2 country code                        |
| `language`      | `str \| None`  | System language                                        |
| `raw`           | `dict \| None` | Full raw `get_config` response for anything not mapped |

### Caching and freshness

The config is cached in `HassCore` beside the state cache and the registry
snapshots — `get_ha_config()` never hits the network:

- Primed on every (re)connect via HA's `get_config` WebSocket command.
- Refreshed automatically when HA fires the `core_config_updated` event (e.g.
  after changing the home location or unit system in HA's settings).
- A failed refresh keeps the last good snapshot rather than corrupting it.
- Before the first successful fetch, a conservative default is returned
  (latitude/longitude `0.0`, `metric`, `UTC`, version `"unknown"`).

### HA core config raises

- `DomovoyHassNotEnabledError` — HA is not configured.

## Optional Home Assistant

Home Assistant integration is optional. When `hass_url` and `hass_access_token`
are not set in `config.yml`, Domovoy runs without HA connectivity. This is
useful for webhook-only apps or standalone automation logic.

### Checking Availability

Use `is_enabled()` to check if HA integration is available at runtime:

```python
async def initialize(self) -> None:
    if self.hass.is_enabled():
        self.callbacks.listen_state(entity_id, self.on_change)
    else:
        self.log.info("Running without Home Assistant")
```

### Error Handling

Calling any HA method (e.g., `get_state()`, `call_service()`) when HA is not
configured raises `DomovoyHassNotEnabledError`. Use `is_enabled()` to guard
HA-dependent code paths.

## Scene Snapshots and Restore

Capture the current state of entities into an ephemeral Home Assistant scene,
then restore them all at once. Useful for automations that temporarily change
state (e.g., "flash lights red on alert, then restore to original") and need
to replay the exact previous state.

### Basic Usage

```python
# Capture current state
snapshot = await self.hass.snapshot([light_a, light_b])

# Make temporary changes
await self.hass.services.light.turn_on(
    entity_id=[light_a, light_b],
    color_name="red",
    brightness=255
)
await self.flash_alert()

# Restore original state
await snapshot.restore()
```

### With Explicit Scene ID

```python
# Use a specific scene entity ID (defaults to auto-generated `scene.domovoy_snapshot_<uuid>`)
snapshot = await self.hass.snapshot(
    [light_a, light_b],
    scene_id="scene.alert_snapshot"
)

# Scene is created in Home Assistant and can be manually triggered via HA UI
await snapshot.restore()
```

### Notes

- **Ephemeral scenes**: Snapshots are stored in HA's state cache and do not
  survive HA restarts. For persistent state storage, use
  [`self.storage`](storage.md) or Home Assistant helpers.
- **Per-domain restore strategies**: HA's `scene.turn_on` applies domain-specific
  logic (light brightness/color, switch on/off, media volume, etc.) with
  sensible defaults.
- **EntityGroup support**: Snapshots accept either a list of entity IDs or an
  EntityGroup, automatically extracting `.entities`.

### Media Helper Internals

Scene snapshots are thin sugar over Home Assistant's `scene.create` with the
`snapshot_entities` parameter and `scene.turn_on` service call:

```python
# Equivalent manual implementation
await self.hass.call_service(
    "scene.create",
    scene_id="scene.manual_snapshot",
    snapshot_entities=[light_a, light_b],
)
# ... later ...
await self.hass.call_service(
    "scene.turn_on",
    entity_id="scene.manual_snapshot",
)
```

## Update and Supervisor Awareness

Domovoy exposes two read-only helpers on `self.hass` for monitoring software
updates and interacting with the Home Assistant Supervisor:

- `self.hass.updates` — reads `update.*` entities from the local state cache.
- `self.hass.supervisor` — restarts Supervisor add-ons (HAOS / Supervised only).

### Checking for Pending Updates

```python
async def initialize(self) -> None:
    # Check for any pending software updates
    pending = self.hass.updates.pending()
    if pending:
        for update in pending:
            self.log.info(
                "Update available: {title} ({installed} → {latest})",
                title=update.title,
                installed=update.installed_version,
                latest=update.latest_version,
            )
    else:
        self.log.info("All software is up to date.")
```

`pending()` returns a list of `UpdateInfo` objects, one per `update.*` entity
that has an available update. An entity is considered pending when:

- Its HA state is `"on"` (the canonical update entity semantics), **or**
- Both `installed_version` and `latest_version` are known and differ.

`all()` returns every `update.*` entity in the cache regardless of update state:

```python
all_updates = self.hass.updates.all()
for u in all_updates:
    self.log.debug(
        "{title}: installed={installed}, latest={latest}",
        title=u.title,
        installed=u.installed_version,
        latest=u.latest_version,
    )
```

Both methods read from the locally cached state — they never hit the network.

#### `UpdateInfo` fields

| Field               | Type          | Description                                 |
| ------------------- | ------------- | ------------------------------------------- |
| `entity_id`         | `str`         | Full HA entity id, e.g. `update.ha_core`    |
| `title`             | `str`         | Human-readable software name                |
| `installed_version` | `str \| None` | Currently running version (None if unknown) |
| `latest_version`    | `str \| None` | Available update version (None if unknown)  |

### Supervisor: Restarting Add-ons

The Supervisor API is only available on HAOS and Supervised installations. On
Core or Container installs, Supervisor helpers raise
`HassSupervisorNotAvailableError`.

```python
from domovoy.plugins.hass import HassSupervisorNotAvailableError
from domovoy.core.errors import DomovoyHassNotEnabledError

async def restart_zigbee_bridge(self) -> None:
    try:
        await self.hass.supervisor.restart_addon("core_zigbee2mqtt")
        self.log.info("Zigbee2MQTT restarted successfully.")
    except HassSupervisorNotAvailableError:
        self.log.warning("Supervisor not available on this HA install type.")
    except DomovoyHassNotEnabledError:
        self.log.warning("Home Assistant is not configured.")
```

**Check availability first** to branch before attempting any Supervisor call:

```python
if self.hass.supervisor.is_available():
    await self.hass.supervisor.restart_addon("a0d7b954_homeassistant")
else:
    self.log.warning("Supervisor is not available; skipping addon restart.")
```

`is_available()` is a best-effort check based on the presence of a
`update.home_assistant_supervisor*` entity in the cache. It may return `False`
transiently during startup before the entity has loaded.

#### Graceful degradation

| Situation                      | Result                                             |
| ------------------------------ | -------------------------------------------------- |
| HAOS / Supervised install      | `restart_addon()` calls `hassio.addon_restart`     |
| Core / Container install       | Raises `HassSupervisorNotAvailableError`           |
| HA not configured              | Raises `DomovoyHassNotEnabledError`                |
| `hassio` service returns error | Re-raises unless the message indicates "not found" |

### Listening for Updates (via state listeners)

`update.*` entities are normal HA entities and work with all existing state
listeners. Use `listen_state` to react when an update becomes available:

```python
async def initialize(self) -> None:
    # Fire when the HA Core update entity turns "on" (update available)
    self.callbacks.listen_state(
        entities.update.home_assistant_core_update,
        self._on_core_update,
        to="on",
    )

async def _on_core_update(self, entity_id, new) -> None:
    self.log.warning("Home Assistant Core update available!")
```

## Media Player and TTS Announce Helpers

`self.hass.media` provides a small, focused set of helpers for the most common
media player tasks: announcing text via TTS, playing media content, pausing, and
setting volume.

### Announcing Text via TTS

The `announce()` method is the high-level entry point for TTS announcements.
It handles the common pattern of setting a volume, speaking the message, and
optionally restoring state afterwards.

```python
# Basic announcement on a single speaker (uses tts.cloud_say by default)
await self.hass.media.announce(
    entities.media_player.kitchen,
    "Dinner is ready",
)

# Custom TTS engine
await self.hass.media.announce(
    entities.media_player.kitchen,
    "Guten Morgen",
    tts_engine="tts.google_translate_say",
    language="de",
)

# Set volume for the announcement, then leave it at the new level
await self.hass.media.announce(
    entities.media_player.living_room,
    "Front door opened",
    volume=0.7,
)

# Full pattern: snapshot current state, announce at loud volume, restore afterwards
await self.hass.media.announce(
    entities.media_player.kitchen,
    "Alarm: timer finished",
    tts_engine="tts.cloud_say",
    volume=0.8,
    resume=True,   # snapshot before → restore after
)

# Announce on multiple speakers simultaneously
await self.hass.media.announce(
    [entities.media_player.kitchen, entities.media_player.bedroom],
    "It is time to wake up",
    volume=0.5,
    resume=True,
)
```

**Parameters:**

| Parameter    | Default           | Description                                                           |
| ------------ | ----------------- | --------------------------------------------------------------------- |
| `targets`    | (required)        | One entity or a list of `media_player.*` entities.                    |
| `message`    | (required)        | The text to speak.                                                    |
| `tts_engine` | `"tts.cloud_say"` | Full HA service name of the TTS engine entity.                        |
| `volume`     | `None`            | Volume level 0.0–1.0. Omit to leave volume unchanged.                 |
| `resume`     | `False`           | Snapshot state before changes; restore after the TTS call.            |
| `language`   | `None`            | BCP-47 language code forwarded as a TTS option (e.g. `"en-US"`).      |
| `options`    | `None`            | Extra TTS options dict merged with `language` when both are provided. |

**Announcement flow when `resume=True`:**

1. `scene.create` (snapshot current media player state and volume).
2. `media_player.volume_set` (if `volume` is given).
3. `tts.speak` (the announcement).
4. `scene.turn_on` (restore snapshot — always runs, even if TTS fails).

**Integration notes:**

- The default TTS engine is `tts.cloud_say` (Home Assistant Cloud / Nabu Casa).
  Change `tts_engine` to whichever engine you have configured.
- `tts.speak` is the current HA API for TTS-based announcements. It works with
  any `media_player` entity regardless of whether the integration supports HA's
  native `announce` flag on `play_media`.
- `resume=True` uses scene snapshot/restore. Restore fidelity
  depends on the integration — some media players resume playback exactly; others
  may restart the current track.
- HA provides no "wait for TTS to finish" API. If your integration plays TTS
  asynchronously, add a `run_in` delay before relying on the restored state.

### Playing Media Content

```python
# Play a specific media item
await self.hass.media.play(
    entities.media_player.kitchen,
    media_id="https://example.com/morning_playlist",
    media_type="playlist",
)

# Resume previously paused playback
await self.hass.media.play(entities.media_player.kitchen)

# Play and add to queue
await self.hass.media.play(
    entities.media_player.living_room,
    media_id="spotify:playlist:37i9dQZF1DXcBWIGoYBM5M",
    media_type="playlist",
    enqueue="add",
)
```

When `media_id` is provided, `media_player.play_media` is called; when omitted,
`media_player.media_play` (resume) is called. `media_type` is required when
`media_id` is set (`ValueError` is raised otherwise).

### Pausing Playback

```python
await self.hass.media.pause(entities.media_player.kitchen)

# Pause multiple players
await self.hass.media.pause([
    entities.media_player.kitchen,
    entities.media_player.bedroom,
])
```

### Setting Volume

```python
# Set kitchen speaker to 40% volume
await self.hass.media.set_volume(entities.media_player.kitchen, 0.4)

# Set multiple speakers at once
await self.hass.media.set_volume(
    [entities.media_player.kitchen, entities.media_player.office],
    0.3,
)
```

Volume is a float in the range `0.0` (muted) to `1.0` (maximum). Values outside
this range are accepted by HA but may be clamped by the underlying integration.

### HA-Disabled Behaviour

All `self.hass.media.*` methods raise
`DomovoyHassNotEnabledError` when Home Assistant is not configured. The
`self.hass.media` attribute itself is always present — guard calls with
`self.hass.is_enabled()` if your app runs in both HA and standalone modes.

```python
if self.hass.is_enabled():
    await self.hass.media.announce(
        entities.media_player.kitchen,
        "Domovoy started",
    )
```

### Under the Hood

The helpers are thin wrappers over these HA service calls:

| Method            | Service                    | Key payload fields                                 |
| ----------------- | -------------------------- | -------------------------------------------------- |
| `announce()`      | `tts.speak`                | `entity_id` = TTS engine; `media_player_entity_id` |
| `play(media_id=)` | `media_player.play_media`  | `media_content_id`, `media_content_type`           |
| `play()`          | `media_player.media_play`  | `entity_id`                                        |
| `pause()`         | `media_player.media_pause` | `entity_id`                                        |
| `set_volume()`    | `media_player.volume_set`  | `entity_id`, `volume_level`                        |

Key source files:

- `domovoy/plugins/hass/media.py`: `MediaHelper` class
- `domovoy/plugins/hass/__init__.py`: `HassPlugin.media` attribute
- `tests/test_hass_media_tts.py`: golden-payload and flow tests
