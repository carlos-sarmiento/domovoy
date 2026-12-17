# Entity Groups

Entity groups bundle a list of entities into a single object with
aggregate reads ("are all doors closed?", "lowest battery across sensors") and
**edge-triggered aggregate listeners** ("fire once when the last door closes").
They replace the hand-rolled list comprehensions from the
[State Management](state-management.md) guide.

## Creating a Group

Use `self.hass.group()` with any list of entity IDs:

```python
from domovoy.plugins.hass.entity_id import EntityID

class DoorMonitor(AppBase[DoorMonitorConfig]):
    async def initialize(self) -> None:
        e = self.hass.entities
        self.doors = self.hass.group([
            e.binary_sensor.front_door,
            e.binary_sensor.back_door,
            e.binary_sensor.garage_door,
        ])
```

Duplicates are removed (first occurrence wins) and member order is preserved.
Groups are cheap views over the live state cache — no snapshot is taken, and
every read reflects the current cached state.

### Groups from the Registry

Groups compose directly with the [registry helpers](hass.md),
which return `list[EntityID]`:

```python
# Every light in the kitchen
kitchen_lights = self.hass.group(
    self.hass.registry.entities(area="kitchen", domain="light")
)

# Everything labelled "battery-powered"
battery_devices = self.hass.group(
    self.hass.registry.entities(label="battery-powered")
)
```

Note the membership is resolved **once**, at group creation time. If entities
are added to the area later, re-create the group (e.g. in `initialize()`, which
re-runs on hot reload).

## Aggregate Reads

All reads are backed by the state cache and never hit the network:

```python
doors.all("off")            # bool: every member is "off" (empty group -> True)
doors.any("on")             # bool: at least one member is "on" (empty -> False)
doors.count_where("on")     # int: number of members currently "on"
doors.entities_in("on")     # list[EntityID]: the members currently "on"
doors.where(lambda s: ...)  # list[EntityID]: members matching a predicate
doors.states()              # dict[EntityID, state | None]: all member states
doors.entities              # list[EntityID]: the member ids
```

Numeric aggregation parses each state with `float()` semantics; states that do
not parse (e.g. `"unavailable"`, `"unknown"`) are skipped. When no member has a
numeric state, the result is `None`:

```python
batteries = self.hass.group(battery_sensors)
batteries.min()    # float | None: lowest numeric state
batteries.max()    # float | None: highest numeric state
batteries.mean()   # float | None: arithmetic mean of numeric states
```

Members missing from the state cache (removed entities, not-yet-loaded
entities) read as `None` — they never equal a real state value, so `all(...)`
treats them as non-matching.

### Using Groups with Service Calls

`group.entities` feeds straight into service calls:

```python
kitchen_lights = self.hass.group(
    self.hass.registry.entities(area="kitchen", domain="light")
)
await self.hass.services.light.turn_off(entity_id=kitchen_lights.entities)
```

## Aggregate Listeners

`self.callbacks.listen_group(group, callback, when=...)` fires the callback
**once** each time the truth value of `when(group)` flips from `False` to
`True` — not on every member change. The classic use cases:

```python
async def initialize(self) -> None:
    e = self.hass.entities
    doors = self.hass.group([
        e.binary_sensor.front_door,
        e.binary_sensor.back_door,
        e.binary_sensor.garage_door,
    ])

    # Fires once when the LAST door closes.
    self.callbacks.listen_group(
        doors,
        self.on_all_doors_closed,
        when=lambda g: g.all("off"),
    )

    # Fires once when the FIRST door opens.
    self.callbacks.listen_group(
        doors,
        self.on_any_door_open,
        when=lambda g: g.any("on"),
    )

async def on_all_doors_closed(self) -> None:
    self.log.info("House is sealed")

async def on_any_door_open(self) -> None:
    self.log.info("A door just opened")
```

The `when=` predicate is any callable taking the group and returning a bool, so
thresholds and numeric conditions work too:

```python
# Two or more windows open
self.callbacks.listen_group(
    windows, self.on_drafty, when=lambda g: g.count_where("on") >= 2,
)

# Page once when the lowest battery dips below 20%
def low_battery(g) -> bool:
    lowest = g.min()
    return lowest is not None and lowest < 20

self.callbacks.listen_group(batteries, self.on_low_battery, when=low_battery)
```

### Edge-Trigger Semantics

- The predicate's truth value is captured at registration time; the callback
  fires only on a **transition** into `True` after that.
- While the predicate stays `True`, further member changes do not re-fire.
- When the predicate returns to `False`, the listener re-arms; the next flip to
  `True` fires again.
- A predicate that is already `True` at registration does **not** fire until
  the condition is left and re-entered.
- The callback takes no arguments — it typically closes over the group and
  re-reads aggregates inside the handler.

Under the hood, `listen_group` registers a normal `listen_state` on every
member; the shared closure re-evaluates the predicate per event and tracks the
previous truth value, which is what dedupes simultaneous member changes into a
single fire.

### Cleanup

`listen_group` returns one callback id per member. The registrations are owned
by the app wrapper, so they are cancelled automatically on app termination and
hot reload — no manual teardown needed. To unregister early, cancel all
returned ids:

```python
ids = self.callbacks.listen_group(doors, self.on_sealed, when=lambda g: g.all("off"))
...
for cid in ids:
    self.callbacks.cancel_callback(cid)
```

## Groups vs. Multi-Entity `listen_state`

`listen_state` already accepts a list of entities, but it fires **per member
change**. Use it when you want to react to each entity individually; use
`listen_group` when you want to react to the **aggregate** ("the last one
closed", "the first one opened") without tracking membership state yourself.
