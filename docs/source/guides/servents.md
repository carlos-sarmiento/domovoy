# ServEnts Guide

ServEnts allows you to create Home Assistant entities directly from Python code.

:::{note} ServEnts requires the
[ServEnts custom component](https://github.com/carlos-sarmiento/servents) to be
installed in Home Assistant. :::

## Overview

Instead of manually creating helpers in Home Assistant, ServEnts lets you:

- Create sensors, switches, buttons, and other entities from Python
- Update entity states programmatically
- React to entity interactions (button presses, switch toggles)

## Creating Entities

The sections below describe creation patterns and examples.

### Sensors

Create a sensor to display values:

```python
async def initialize(self) -> None:
    self.temperature_sensor = await self.servents.create_sensor(
        servent_id="room_temperature",
        name="Room Temperature",
        device_class="temperature",
        unit_of_measurement="°F",
        state_class="measurement",
    )

    # Update the sensor value
    await self.temperature_sensor.set_to(72.5)
```

### Unit and Device Class Validation

Home Assistant silently logs a warning when a sensor's `unit_of_measurement`
is incompatible with its `device_class` — and breaks long-term statistics.
Domovoy validates the combination at `create_sensor` time and raises
`ServentInvalidConfigurationError` before any service call is made.

```python
# This raises ServentInvalidConfigurationError immediately —
# "F" is not a valid temperature unit (should be "°F")
await self.servents.create_sensor(
    "outdoor_temp", "Outdoor Temperature",
    device_class="temperature",
    unit_of_measurement="F",   # wrong
)
```

#### SensorUnits constants

Import `SensorUnits` for tab-completion-friendly unit strings instead of
bare strings:

```python
from domovoy.plugins.servents.sensor_units import SensorUnits

self.temperature_sensor = await self.servents.create_sensor(
    "room_temperature", "Room Temperature",
    device_class="temperature",
    unit_of_measurement=SensorUnits.temperature.celsius,  # "°C"
    state_class="measurement",
)

self.power_sensor = await self.servents.create_sensor(
    "solar_power", "Solar Power",
    device_class="power",
    unit_of_measurement=SensorUnits.power.kilowatts,      # "kW"
    state_class="measurement",
)

self.battery_sensor = await self.servents.create_sensor(
    "battery_level", "Battery Level",
    device_class="battery",
    unit_of_measurement=SensorUnits.percentage,           # "%"
    state_class="measurement",
)
```

Available top-level namespaces on `SensorUnits`:

| Namespace / constant        | Device class(es)                     | Example value         |
| --------------------------- | ------------------------------------ | --------------------- |
| `SensorUnits.temperature.*` | `temperature`, `temperature_delta`   | `"°C"`, `"°F"`, `"K"` |
| `SensorUnits.energy.*`      | `energy`, `energy_storage`           | `"kWh"`, `"Wh"`       |
| `SensorUnits.power.*`       | `power`                              | `"W"`, `"kW"`         |
| `SensorUnits.pressure.*`    | `pressure`, `atmospheric_pressure`   | `"hPa"`, `"psi"`      |
| `SensorUnits.speed.*`       | `speed`, `wind_speed`                | `"m/s"`, `"km/h"`     |
| `SensorUnits.volume.*`      | `volume`, `gas`, `water`             | `"L"`, `"m³"`         |
| `SensorUnits.length.*`      | `distance`                           | `"m"`, `"km"`         |
| `SensorUnits.mass.*`        | `weight`                             | `"kg"`, `"lb"`        |
| `SensorUnits.voltage.*`     | `voltage`                            | `"V"`, `"mV"`         |
| `SensorUnits.current.*`     | `current`                            | `"A"`, `"mA"`         |
| `SensorUnits.frequency.*`   | `frequency`                          | `"Hz"`, `"kHz"`       |
| `SensorUnits.percentage`    | `battery`, `humidity`, `moisture`    | `"%"`                 |
| `SensorUnits.lux`           | `illuminance`                        | `"lx"`                |
| `SensorUnits.degrees`       | `wind_direction`                     | `"°"`                 |
| `SensorUnits.ppm`           | `carbon_monoxide`, `carbon_dioxide`  | `"ppm"`               |
| `SensorUnits.ug_m3`         | `nitrogen_dioxide`, `pm1`, `pm25`, … | `"μg/m³"`             |
| `SensorUnits.db` / `.dbm`   | `signal_strength`, `sound_pressure`  | `"dB"`, `"dBm"`       |

For the full mapping of every device class to its accepted unit set see
`domovoy.plugins.servents.sensor_units.DEVICE_CLASS_UNITS`.

Device classes with no unit constraint at all — `monetary` (any ISO 4217
currency code), and classes Domovoy does not recognise — are passed through
without validation so future HA additions do not require a Domovoy update.

### Binary Sensors

Create on/off state sensors:

```python
async def initialize(self) -> None:
    self.door_sensor = await self.servents.create_binary_sensor(
        servent_id="door_open",
        name="Front Door",
        device_class="door",
    )

    # Set state
    await self.door_sensor.set_on()   # Set to "on"
    await self.door_sensor.set_off()  # Set to "off"
    await self.door_sensor.set_to(True)  # Using boolean
```

### Switches

Create toggleable switches:

```python
async def initialize(self) -> None:
    self.automation_switch = await self.servents.create_switch(
        servent_id="automation_enabled",
        name="Automation Enabled",
        device_class="switch",
        on_change=self.on_automation_toggled,  # optional change callback
    )

    # Check and control state
    if self.automation_switch.is_on():
        await self.automation_switch.set_off()

async def on_automation_toggled(self, new: bool, old: bool | None) -> None:
    # Receives typed bool values; old is None if the previous state was unknown
    self.log.info("Automation enabled: {new}", new=new)
```

### Buttons

Create buttons that trigger callbacks:

```python
async def initialize(self) -> None:
    self.reset_button = await self.servents.listen_button_press(
        callback=self.on_reset_pressed,
        button_name="Reset Counter",
        event_name_to_fire="counter_reset",
    )

async def on_reset_pressed(self) -> None:
    self.log.info("Reset button pressed!")
    self.counter = 0
```

### Number Inputs

Create adjustable number inputs:

```python
async def initialize(self) -> None:
    self.threshold = await self.servents.create_number(
        servent_id="temperature_threshold",
        name="Temperature Threshold",
        mode="slider",  # or "box"
        min_value=60,
        max_value=90,
        step=1,
        unit_of_measurement="°F",
        default_state=75,
    )

    # Get current value
    current = self.threshold.get_state()
```

### Select Inputs

Create dropdown selectors:

```python
async def initialize(self) -> None:
    self.mode_select = await self.servents.create_select(
        servent_id="operating_mode",
        name="Operating Mode",
        options=["Auto", "Manual", "Off"],
        default_state="Auto",
    )

    # Set value
    await self.mode_select.set_to("Manual")
```

### Text Inputs

Create free-text input fields editable directly from the HA dashboard:

```python
from domovoy.plugins.servents import TextMode

async def initialize(self) -> None:
    self.away_msg = await self.servents.create_text(
        servent_id="away_message",
        name="Away Message",
        mode=TextMode.TEXT,      # or TextMode.PASSWORD for masked input
        max_length=120,
        default_state="Be back soon",
        on_change=self.on_message_changed,
    )

    # Read current value
    current = self.away_msg.get_state()  # -> str | None

    # Write a value (validates length/pattern before service call)
    await self.away_msg.set_to("Away until Monday")

async def on_message_changed(self, new: str | None, old: str | None) -> None:
    self.log.info("Message changed from {old} to {new}", old=old, new=new)
```

**Configuration options:**

| Parameter       | Type                | Default  | Description                                                         |
| --------------- | ------------------- | -------- | ------------------------------------------------------------------- |
| `mode`          | `TextMode` or `str` | `"text"` | `"text"` for plain input, `"password"` for masked                   |
| `min_length`    | `int \| None`       | `None`   | Minimum string length (validated in `set_to`)                       |
| `max_length`    | `int \| None`       | `None`   | Maximum string length (validated in `set_to`)                       |
| `pattern`       | `str \| None`       | `None`   | Regex pattern (Python `re.fullmatch` semantics)                     |
| `default_state` | `str \| None`       | `None`   | Initial value when entity is first created                          |
| `on_change`     | callable            | `None`   | Called with `(new: str \| None, old: str \| None)` on value changes |

`set_to()` validates `min_length`, `max_length`, and `pattern` client-side
before the service call, raising `ValueError` immediately on violation.

### Date, Time, and Datetime Inputs

Create date/time picker inputs editable directly from the HA dashboard.
Wrappers return and accept `datetime.date`, `datetime.time`,
and timezone-aware `datetime.datetime` — never raw strings.

```python
import datetime

async def initialize(self) -> None:
    # Date picker — returns/accepts datetime.date
    self.vacation_end = await self.servents.create_date(
        servent_id="vacation_end",
        name="Vacation Ends",
        default_state=datetime.date(2026, 8, 1),
        on_change=self.on_vacation_changed,
    )

    # Time picker — returns/accepts datetime.time (always local/naive)
    self.wake_time = await self.servents.create_time(
        servent_id="wake_time",
        name="Wake-up Time",
        default_state=datetime.time(7, 30),
        on_change=self.reschedule_alarm,
    )

    # Datetime picker — returns/accepts tz-aware datetime.datetime
    # Naive values are localised to the app's configured timezone.
    self.event_start = await self.servents.create_datetime(
        servent_id="event_start",
        name="Event Start",
        default_state=datetime.datetime(2026, 8, 1, 9, 0),
        on_change=self.on_event_changed,
    )

    # Read current values
    end_date: datetime.date | None = self.vacation_end.get_state()
    alarm: datetime.time | None = self.wake_time.get_state()
    start: datetime.datetime | None = self.event_start.get_state()  # tz-aware

    # Write values
    await self.vacation_end.set_to(datetime.date(2026, 8, 15))
    await self.wake_time.set_to(datetime.time(8, 0))
    await self.event_start.set_to(datetime.datetime(2026, 8, 1, 10, 0))  # localised

async def reschedule_alarm(self, new: datetime.time | None, old: datetime.time | None) -> None:
    if new is not None:
        await self.callbacks.run_daily(self.ring_alarm, new)

async def on_vacation_changed(self, new: datetime.date | None, old: datetime.date | None) -> None:
    self.log.info("Vacation now ends on {date}", date=new)
```

**Timezone handling for `create_datetime`:**

- `set_to()` accepts both tz-aware and naive `datetime.datetime` objects.
  Naive values are localised to the app's configured timezone (from `meta.get_config_tz()`).
- `get_state()` always returns a tz-aware `datetime.datetime`.
- Wire format: ISO-8601 with UTC offset (`"YYYY-MM-DDTHH:MM:SS+HH:MM"`).

**Common options (all three):**

| Parameter             | Type               | Default | Description                                       |
| --------------------- | ------------------ | ------- | ------------------------------------------------- |
| `default_state`       | typed or `None`    | `None`  | Initial value when entity is first created        |
| `on_change`           | callable or `None` | `None`  | Called with `(new, old)` typed values on changes  |
| `entity_category`     | `EntityCategory`   | `None`  | `"config"` or `"diagnostic"` for display grouping |
| `disabled_by_default` | `bool`             | `False` | Start disabled in HA (requires manual enable)     |

**Note:** The HA `date` and `time` platforms and the `date_time` platform must
be registered in the ServEnts custom component for these entities to appear in
the UI.

### Event Entities (Stateless Triggers)

Event entities record **stateless occurrences** in the HA history
without requiring a fake binary sensor to flip on and off. The dashboard shows
"last triggered 5 min ago" and HA automations can trigger on the event. Ideal
for doorbells, button presses, power-meter pattern detections, or any occurrence
that needs history but not persistent on/off state.

```python
async def initialize(self) -> None:
    self.doorbell = await self.servents.create_event(
        servent_id="doorbell",
        name="Doorbell",
        event_types=["pressed", "held"],
        device_class="doorbell",
    )

    # Later — when the doorbell fires:
    await self.doorbell.trigger("pressed", attributes={"confidence": 0.93})
    await self.doorbell.trigger("held")
```

Each `trigger()` call:

1. Validates `event_type` against the `event_types` list declared at creation
   (raises `ValueError` immediately if the type is not allowed).
2. Calls the `servents.trigger_event` component service, which advances the HA
   entity state to the current ISO-8601 timestamp and appends a history record
   with `event_type` as an attribute.

`get_state()` returns the ISO-8601 timestamp of the most recent trigger, or
`None` / `"unknown"` if the entity has never been triggered.

Event entity options:

| Parameter             | Type           | Default | Notes                                               |
| --------------------- | -------------- | ------- | --------------------------------------------------- |
| `servent_id`          | `str`          |         | Unique id (app-name prefix added automatically)     |
| `name`                | `str`          |         | Display name in the HA UI                           |
| `event_types`         | `list[str]`    |         | **Required.** Non-empty list of allowed event types |
| `device_class`        | `str \| None`  | `None`  | e.g. `"doorbell"`, `"button"`, `"motion"`           |
| `fixed_attributes`    | `dict \| None` | `None`  | Static attributes sent with every trigger           |
| `entity_category`     | `str \| None`  | `None`  | `"config"` or `"diagnostic"`                        |
| `disabled_by_default` | `bool`         | `False` | Start disabled in HA                                |

**Availability:** `set_unavailable()` and `set_available()` work identically to
other entity types. Note that `trigger()` does NOT restore
availability — it calls `servents.trigger_event`, not `servents.update_state`.
Use `set_available()` explicitly or re-create the entity to restore availability
after `set_unavailable()`.

**Note:** The HA `event` platform must be registered in the ServEnts custom
component for these entities to appear in the UI. Event entities require
component support for the `servents.trigger_event` service.

### Threshold Binary Sensors

Create binary sensors that automatically trigger based on another sensor's
value:

```python
async def initialize(self) -> None:
    # Automatically turns on when pump pressure > 5
    self.pump_running = await self.servents.create_threshold_binary_sensor(
        servent_id="pump_is_running",
        name="Pump Running",
        entity_id=entities.sensor.pump_pressure,
        lower=5,  # Threshold value
        upper=100,
        hysteresis=0.5,
    )
```

### Controllable Devices: Lights, Covers, Fans, Climate, Locks, Valves, and Sirens

Controllable entities use a **command/ack protocol**: Home Assistant sends a
desired-state command to your app (`on_command`), your app performs the
physical action, and then confirms the actual state with `report()`. Until
`report()` is called, the entity keeps showing the last reported state.

This lets devices your app drives through raw commands (IR blasters, RF
bridges, serial protocols) appear as native `light`, `cover`, `fan`,
`climate`, `lock`, `valve`, and `siren` entities that dashboards, voice
assistants, and HomeKit understand.

#### Lights

```python
from domovoy.plugins.servents import LightCommand

async def initialize(self) -> None:
    self.ceiling_light = await self.servents.create_light(
        servent_id="ceiling_light",
        name="Ceiling Light",
        supports_brightness=True,
        on_command=self.handle_light_command,
    )

async def handle_light_command(self, command: LightCommand) -> None:
    # command carries partial intent: only the fields HA asked to change
    if command.state is not None:
        await self.send_ir_power(on=command.state)
    if command.brightness is not None:
        await self.send_ir_brightness(command.brightness)

    # Ack: echo the actual state back to Home Assistant
    await self.ceiling_light.report(state=command.state, brightness=command.brightness)
```

#### Covers

```python
from domovoy.plugins.servents import CoverCommand

async def initialize(self) -> None:
    self.blinds = await self.servents.create_cover(
        servent_id="bedroom_blinds",
        name="Bedroom Blinds",
        device_class="blind",
        supports_position=True,
        supports_stop=True,
        on_command=self.handle_cover_command,
    )

async def handle_cover_command(self, command: CoverCommand) -> None:
    if command.action == "open":
        await self.blinds.report(state="opening")
        await self.rf_bridge.open_blinds()
        await self.blinds.report(state="open", position=100)
    elif command.action == "close":
        await self.blinds.report(state="closing")
        await self.rf_bridge.close_blinds()
        await self.blinds.report(state="closed", position=0)
    elif command.position is not None:
        await self.rf_bridge.move_to(command.position)
        await self.blinds.report(state="open", position=command.position)
```

#### Fans

```python
from domovoy.plugins.servents import FanCommand

async def initialize(self) -> None:
    self.fan = await self.servents.create_fan(
        servent_id="ceiling_fan",
        name="Ceiling Fan",
        supports_percentage=True,
        preset_modes=["breeze", "sleep"],
        on_command=self.handle_fan_command,
    )

async def handle_fan_command(self, command: FanCommand) -> None:
    if command.state is not None:
        await self.send_ir_fan_power(on=command.state)
    if command.percentage is not None:
        await self.send_ir_fan_speed(command.percentage)

    await self.fan.report(state=command.state, percentage=command.percentage)
```

#### Climate / Thermostats

`create_climate` is the richest controllable platform. It turns a control loop
you write in Python — a smart-plug space heater plus a temperature sensor, a
multi-sensor fusion, a schedule with window-open detection — into a single
native HA `climate` card with a target temperature, an HVAC mode, and a
current-temperature readout.

Climate state is **multi-dimensional**: the HVAC mode is the entity *state*,
while the setpoints, fan/preset/swing selections, and the measured
temperature/humidity are *attributes*. `report()` reflects that split —
`hvac_mode` becomes the state and every other keyword becomes an attribute.

```python
from domovoy.plugins.servents import ClimateCommand

async def initialize(self) -> None:
    self.thermostat = await self.servents.create_climate(
        servent_id="office_heat",
        name="Office Heater",
        hvac_modes=["off", "heat"],   # "off" is always included
        min_temp=15, max_temp=25, temp_step=0.5,
        on_command=self.handle_climate_command,
    )
    # Publish the initial reading (out-of-band report, no command needed)
    await self.thermostat.report(hvac_mode="off", current_temperature=19.5)

    # Push live sensor readings whenever your temperature sensor changes
    self.callbacks.listen_state(
        self.hass.entities.sensor.office_temperature,
        self.on_temperature,
    )

async def handle_climate_command(self, command: ClimateCommand) -> None:
    # Partial intent: HA changes one dimension at a time
    if command.hvac_mode is not None:
        await self.set_heater(on=command.hvac_mode == "heat")
        await self.thermostat.report(hvac_mode=command.hvac_mode)
    if command.target_temperature is not None:
        self.target = command.target_temperature
        await self.thermostat.report(target_temperature=command.target_temperature)

async def on_temperature(self, new: str) -> None:
    current = float(new)
    action = "heating" if current < self.target else "idle"
    await self.thermostat.report(
        current_temperature=current,
        hvac_action=action,
    )
```

Feature flags advertised to HA mirror the config:

- **Single vs range setpoint are mutually exclusive.**
  `supports_target_temperature=True` (default) is a single-setpoint thermostat;
  `supports_target_temperature_range=True` is a heat/cool range thermostat with
  `target_temp_low` / `target_temp_high`. Setting both (or neither) raises
  `ServentInvalidConfigurationError` at creation time.
- `fan_modes`, `preset_modes`, and `swing_modes` advertise the matching HA
  feature and populate the picker only when non-empty. The selected mode arrives
  on the command as `command.fan_mode` / `command.preset_mode` /
  `command.swing_mode`.
- `hvac_modes` must be a subset of `off` / `heat` / `cool` / `heat_cool` /
  `auto` / `dry` / `fan_only`; `off` is always included. `min_temp` must be
  strictly less than `max_temp`. `temperature_unit` is `"C"` (default) or
  `"F"`.

`report()` accepts `hvac_mode`, `target_temperature`, `target_temp_high`,
`target_temp_low`, `current_temperature`, `current_humidity`, `fan_mode`,
`preset_mode`, `swing_mode`, and `hvac_action` (`heating` / `cooling` / `idle`
/ `off` — what the device is actually doing). Only the fields you pass are sent.
Typed accessors are available: `get_hvac_mode()`, `get_current_temperature()`,
and `get_target_temperature()`.

#### Locks

`create_lock` turns a relay or raw-command actuator into a real
HA `lock` — HA asks for confirmation before unlocking, and HomeKit shows a
proper lock tile. The classic use case is a driveway gate relay that should
not look like a light switch.

```python
from domovoy.plugins.servents import LockCommand

async def initialize(self) -> None:
    self.gate = await self.servents.create_lock(
        servent_id="driveway_gate",
        name="Driveway Gate",
        supports_open=True,          # momentary release button in HA
        code_format=r"^\d{4}$",      # optional: HA prompts for a code
        on_command=self.handle_gate_command,
    )
    await self.gate.report(state="locked")

async def handle_gate_command(self, command: LockCommand) -> None:
    if command.code is not None and command.code != self.config.gate_pin:
        self.log.warning("Wrong gate code entered")
        await self.gate.report()  # ack without changing state
        return

    if command.action == "lock":
        await self.gate.report(state="locking")
        await self.relay.engage_lock()
        await self.gate.report(state="locked")
    elif command.action == "unlock":
        await self.gate.report(state="unlocking")
        await self.relay.release_lock()
        await self.gate.report(state="unlocked")
    elif command.action == "open":
        await self.relay.pulse_open()
        await self.gate.report(state="open")
```

- `LockCommand.action` is `"lock"`, `"unlock"`, or `"open"` (`"open"` only
  arrives when `supports_open=True`).
- `LockCommand.code` carries the user-entered code when `code_format` is set;
  it is `None` otherwise. Validate it yourself — HA only checks the format.
- `report()` accepts the full HA lock vocabulary: `locked`, `locking`,
  `unlocking`, `unlocked`, `jammed`, `opening`, `open`.
- Typed accessors: `get_state()`, `is_locked()`, `is_unlocked()`.

#### Valves

`create_valve` mirrors the cover contract (open/close/stop/
position) but renders as a fluid controller — the natural fit for an
irrigation master valve or a gas shutoff your app drives.

```python
from domovoy.plugins.servents import ValveCommand

async def initialize(self) -> None:
    self.master_valve = await self.servents.create_valve(
        servent_id="irrigation_master",
        name="Irrigation Master",
        device_class="water",        # or "gas"
        supports_position=True,
        supports_stop=True,
        on_command=self.handle_valve_command,
    )
    await self.master_valve.report(state="closed", position=0)

async def handle_valve_command(self, command: ValveCommand) -> None:
    if command.action == "open":
        await self.master_valve.report(state="opening")
        await self.actuator.open_fully()
        await self.master_valve.report(state="open", position=100)
    elif command.action == "close":
        await self.master_valve.report(state="closing")
        await self.actuator.close_fully()
        await self.master_valve.report(state="closed", position=0)
    elif command.action == "stop":
        await self.actuator.halt()
        await self.master_valve.report(state="open", position=self.actuator.position)
    elif command.position is not None:
        await self.actuator.move_to(command.position)
        await self.master_valve.report(state="open", position=command.position)
```

- `ValveCommand.action` is `"open"`, `"close"`, or `"stop"`;
  `ValveCommand.position` (0-100) arrives when the user drags the position
  slider (requires `supports_position=True`).
- `report()` accepts `state` (`opening` / `open` / `closing` / `closed`) and
  `position` (0-100).

#### Sirens

`create_siren` exposes a binary on/off alarm device with
optional tone, volume, and duration parameters — advertise only the
capabilities your hardware actually has.

```python
from domovoy.plugins.servents import SirenCommand

async def initialize(self) -> None:
    self.alarm = await self.servents.create_siren(
        servent_id="garage_alarm",
        name="Garage Alarm",
        available_tones=["fire", "warning"],  # advertises TONES feature
        supports_volume_set=True,
        supports_duration=True,
        on_command=self.handle_siren_command,
    )
    await self.alarm.report(state=False)

async def handle_siren_command(self, command: SirenCommand) -> None:
    if command.state:
        await self.horn.sound(
            tone=command.tone or "warning",
            volume=command.volume_level or 100,
            seconds=command.duration or 60,
        )
        await self.alarm.report(state=True)
    elif command.state is False:
        await self.horn.silence()
        await self.alarm.report(state=False)
```

- `SirenCommand.state` is `True` for `turn_on`, `False` for `turn_off` — note
  the explicit `is False` check, since `None` means "not asked".
- `tone` / `volume_level` / `duration` only arrive when the matching feature
  was advertised in the config and HA included them in the service call.
- `report()` takes `state: bool`. Typed accessors: `get_state() -> bool | None`,
  `is_on()`, `is_off()`.

#### Command/Ack Semantics

- **Commands carry partial intent.** Every field on `LightCommand`,
  `CoverCommand`, `FanCommand`, `ClimateCommand`, `LockCommand`,
  `ValveCommand`, and `SirenCommand` is optional — only the
  fields HA asked to change are set. Check each field for `None` before acting.
- **`report()` is the only way state moves.** By default the entity is
  non-optimistic: HA keeps showing the last reported state until your app
  calls `report(...)`. `report()` also works out-of-band — call it whenever
  the physical device changes (e.g. someone used the IR remote directly).
- **No-ack timeout.** If your callback does not `report()` within
  `ack_timeout` seconds (default 30) after a command, a warning is logged and
  the HA UI snaps back to the last reported state. Set `ack_timeout=0` to
  disable the warning.
- **Optimistic mode.** Pass `optimistic=True` to have the entity apply the
  commanded state immediately in HA (your callback still runs and can correct
  the state with `report()`). No ack warning is emitted in this mode.
- **Failures are safe.** If `on_command` raises, the exception is logged like
  any other callback error and entity state is left untouched.
- **Hot reload safe.** Command listeners are registered through the callbacks
  plugin, so they are instrumented and cleaned up on app termination.
- Controllable entities do not support `set_to()` — use `report()`.

## Entity State Management

The sections below describe entity-related APIs and patterns.

### Getting State

```python
# Get current state value
state = self.sensor.get_state()  # Returns the state value

# Get full state with attributes
full_state = self.sensor.get_full_state()
attributes = full_state.attributes

# Get the Home Assistant entity ID
entity_id = self.sensor.get_entity_id()
```

### Setting State with Attributes

```python
# Set state with custom attributes
await self.sensor.set_to(
    72.5,  # State value
    {
        "last_updated": str(datetime.now()),
        "source": "local_sensor",
        "icon": "mdi:thermometer",
    },
)
```

### Updating Attributes Only

Sometimes you need to update an entity's attributes without changing its state.
For example, a temperature sensor might update its state every 10 seconds but
refresh a forecast attribute only every 5 minutes. Use `set_attributes()` to
update attributes without recording a state change in Home Assistant's history:

```python
async def refresh_forecast(self):
    forecast_data = await self.fetch_forecast()
    # Only update the forecast attribute; state stays at current reading
    await self.temperature_sensor.set_attributes({
        "forecast": forecast_data,
        "last_refresh": datetime.now().isoformat(),
    })
```

#### Merging vs. Replacing Attributes

By default, `set_to()` **replaces** all attributes:

```python
# Before: attributes are {unit: "°C", source: "sensor"}
await sensor.set_to(25.5, attributes={"location": "living_room"})
# After: attributes are {location: "living_room"}  (unit and source lost!)
```

Use `merge_attributes=True` to merge new attributes with existing ones:

```python
# Before: attributes are {unit: "°C", source: "sensor"}
await sensor.set_to(25.5, attributes={"location": "living_room"}, merge_attributes=True)
# After: attributes are {unit: "°C", source: "sensor", location: "living_room"}
```

#### Availability and Attributes

Calling `set_to()` or `set_available()` automatically restores the entity's
availability. Calling `set_attributes()` does not affect availability:

```python
await sensor.set_unavailable()  # Entity shows as unavailable
await sensor.set_attributes({"new_data": 42})  # Still unavailable
await sensor.set_to(100)  # Back to available with state 100
```

## Availability

A ServEnt entity keeps its last state forever — even across Home Assistant
restarts (the component restores it). That is convenient until the value goes
stale: if an app crashes, the dashboard keeps showing the last (now wrong)
value with no indication anything is broken. Availability control fixes this.

### Marking an entity unavailable yourself

When an entity's upstream data source goes away (a probe times out, an external
API is unreachable, a sensor stops reporting), mark the entity `unavailable` so
the dashboard shows the standard "unavailable" state instead of a stale value:

```python
try:
    reading = await self._poll_sensor()
except UpstreamError:
    await self.temperature.set_unavailable()
    return

await self.temperature.set_to(reading)  # setting state restores availability
```

Key methods on every entity wrapper:

- `await entity.set_unavailable()` — mark the entity `unavailable`.
- `await entity.set_available()` — clear the mark, keeping the last state.
- `await entity.set_to(...)` — writes a new state **and** restores availability
  automatically (you never need to call `set_available()` when you already have
  a fresh value). Controllable entities (`light`/`cover`/`fan`) restore
  availability the same way through `report(...)`.
- `entity.is_unavailable()` — the last availability this wrapper asked for
  (Domovoy-side intent, not a live HA read).

### Auto-unavailable on app failure (default on)

When an app enters the `FAILED` or `TERMINATED` state, Domovoy's engine marks
**every** servent entity that app created as `unavailable`. This is the whole
point of the feature: a crashed presence app no longer leaves the dashboard
saying "Home" three days later.

The write is performed by the engine over its own Home Assistant connection —
not by the (now dead) app — so it works even when the app cannot run any code.
If Home Assistant is down or disconnected at that moment, the failure is logged
and swallowed; it never stalls app termination or reload.

**Hot reload is safe.** A reload terminates then restarts the app. On terminate
the entities go `unavailable`; when the restarted app re-creates or re-reports
them in `initialize()` they come back available. Entities are never permanently
stranded unavailable by a reload, provided the app re-reports state on startup
(which any well-behaved app already does).

**Whole-engine shutdown does NOT flag entities.** A clean `domovoy` stop leaves
entities at their last state (HA is usually going away too); auto-unavailable is
for per-app death only.

### Opting out

Some entities should keep their last value even when the owning app dies (for
example a "last seen" timestamp that is meaningful precisely because it stopped
updating). Opt an individual entity out with `ExtraConfig(auto_unavailable=False)`:

```python
from domovoy.plugins.servents import ExtraConfig

self.last_seen = await self.servents.create_sensor(
    servent_id="last_seen",
    name="Last Seen",
    device_class="timestamp",
    creation_config=ExtraConfig(auto_unavailable=False),
)
```

Opted-out entities are never touched by the engine lifecycle hook; their own
`set_unavailable()` still works if you call it explicitly.

## State Restore Semantics

The sections below describe state-related concepts and patterns.

### What is restored today

The ServEnts component restores state **by default**: every platform inherits
Home Assistant's `RestoreEntity` (sensors use `RestoreSensor`, numbers
`RestoreNumber`), so after a **Home Assistant restart** each entity comes back
with its last known native value, and the ServEnts-owned extra attributes are
revived alongside it. A restored value **overrides** `default_state` —
`default_state` only ever applies when there is no prior state to restore
(first creation, or restore explicitly disabled).

That is usually what you want for inputs (a "Vacation Mode" switch should
survive an HA reboot), but it is wrong for derived/computed sensors: an
"Irrigation runtime today" sensor restored from yesterday's value lies until
the app recomputes it.

### Opting out per entity

Pass `ExtraConfig(restore_state=False)` at creation to ask the component to
skip restoration for that entity and start from `default_state` instead:

```python
from domovoy.plugins.servents import ExtraConfig

self.runtime_today = await self.servents.create_sensor(
    servent_id="runtime_today",
    name="Runtime Today",
    unit_of_measurement="min",
    default_state=0,
    creation_config=ExtraConfig(restore_state=False),
)
```

`restore_state` is accepted by every `create_*` method (it rides
`creation_config` exactly like `wait_for_creation` and `auto_unavailable`).
The default is `True`. The calendar-versioned ServEnts data model sends the
selected value explicitly on every entity definition.

### What restores when — the precedence table

| Event                                    | `restore_state=True` (default)                          | `restore_state=False`                                     |
| ---------------------------------------- | ------------------------------------------------------- | --------------------------------------------------------- |
| First creation (no prior state)          | `default_state` (or no state if unset)                  | `default_state` (or no state if unset)                    |
| Home Assistant restart                   | Last known state restored; `default_state` ignored      | `default_state` (or no state); prior value discarded      |
| Domovoy restart / app hot reload         | State untouched — it lives in HA, which never restarted | State untouched (re-create is a reconfigure, not a reset) |
| Entity re-created with same `servent_id` | Existing state kept (reconfigure path)                  | Existing state kept (reconfigure path)                    |

The flag governs **only** the HA-restart restore path. A Domovoy app reload
never resets entity state either way, because the entity keeps living in Home
Assistant throughout; if you want a fresh value after a reload, write it in
`initialize()` (which well-behaved apps recomputing derived values do anyway).

## Device Configuration

Entities are grouped into devices. By default, each app gets its own device.

### Custom Device Name

```python
async def initialize(self) -> None:
    self.servents.update_default_device_name_for_app("Climate Controller")

    # All entities will be grouped under "Climate Controller"
    self.sensor = await self.servents.create_sensor(...)
```

### Custom Device Configuration

```python
from servents.data_model.entity_configs import DeviceConfig

device_config = DeviceConfig(
    device_id="my_custom_device",
    name="My Custom Device",
    manufacturer="Domovoy",
    model="Climate Controller v2",
)

self.servents.set_default_device_for_app(device_config)
```

### Rich Device Info

The calendar-versioned data model's `DeviceConfig` carries the rich device
metadata that Home Assistant's `DeviceInfo` supports. Use it anywhere the
plugin accepts a device config (`set_default_device_for_app`,
`ExtraConfig(device_config=...)`):

```python
from servents.data_model.entity_configs import DeviceConfig

device_config = DeviceConfig(
    device_id="bedroom_climate",
    name="Bedroom Climate",
    manufacturer="Domovoy",
    model="Climate Controller v2",
    suggested_area="Bedroom",                               # auto-assign to area in Home Assistant
    configuration_url="http://domovoy.local:8081/graphql",  # "Visit" link on the HA device page
    sw_version="1.2.3",                                     # software version
    hw_version="2.0",                                       # hardware version
    serial_number="DEVICE-12345",                           # serial number
)

self.servents.set_default_device_for_app(device_config)
```

**Rich device info fields:**

| Field               | Type          | Description                                                                                          |
| ------------------- | ------------- | ---------------------------------------------------------------------------------------------------- |
| `suggested_area`    | `str \| None` | Auto-assign the device to this area in Home Assistant. Users can override on the device page.        |
| `configuration_url` | `str \| None` | URL to open when clicking "Visit" on the HA device page (e.g., your Domovoy GraphQL UI or app docs). |
| `sw_version`        | `str \| None` | Software version string. Displayed on the device page.                                               |
| `hw_version`        | `str \| None` | Hardware version string. Displayed on the device page.                                               |
| `serial_number`     | `str \| None` | Serial number or unique identifier. Useful for distinguishing multiple instances.                    |

All rich fields are optional and default to `None`; unset fields are omitted
from the wire payload entirely.

### Global Entities

Create entities shared across apps:

```python
from servents.data_model.entity_configs import DeviceConfig
from domovoy.plugins.servents import ExtraConfig

device_config = DeviceConfig(
    device_id="global_controls",
    name="Global Controls",
    app_name="global_controls",
    is_global=True,  # Mark as global
)

self.global_switch = await self.servents.create_switch(
    servent_id="party_mode",
    name="Party Mode",
    creation_config=ExtraConfig(device_config=device_config),
)
```

## Concurrent Entity Creation

Create multiple entities in parallel for faster initialization:

```python
import asyncio

async def initialize(self) -> None:
    sensor, switch, button = await asyncio.gather(
        self.servents.create_sensor("temp", "Temperature"),
        self.servents.create_switch("enabled", "Enabled"),
        self.servents.listen_button_press(
            self.on_press,
            "Reset",
            "reset_event",
        ),
    )

    self.sensor = sensor
    self.switch = switch
    self.button = button
```

## Declarative Entity Definitions

If your app declares several entities, the `asyncio.gather` block above is a
symptom: `initialize()` fills up with creation plumbing before any logic runs.
The declarative layer lets you declare entities as class attributes
and the framework creates them — concurrently — **before** `initialize()` runs,
binding each created wrapper onto the instance:

```python
import datetime

from domovoy.applications import AppBase, AppConfigBase
from domovoy.plugins.servents.descriptors import (
    ServEntNumberDef,
    ServEntSensorDef,
    ServEntSwitchDef,
    ServEntTimeDef,
)


class ClimateApp(AppBase[ClimateConfig]):
    # Declared as class attributes; created concurrently before initialize().
    target = ServEntNumberDef("target_temp", "Target Temperature",
                              "slider", min_value=15, max_value=25)
    enabled = ServEntSwitchDef("enabled", "Enabled", default_state=True,
                               on_change="on_enabled_changed")
    wake = ServEntTimeDef("wake_time", "Wake-up Time",
                          default_state=datetime.time(7, 30),
                          on_change="reschedule")
    status = ServEntSensorDef("status", "Status")

    async def initialize(self) -> None:
        # All descriptors are already created (concurrently) and bound as
        # self.target: ServEntNumber, self.enabled: ServEntSwitch, etc.
        await self.status.set_to("idle")
        current = self.enabled.get_state()  # typed bool

    async def on_enabled_changed(self, new: bool, old: bool | None) -> None:
        ...

    async def reschedule(self, new: datetime.time | None,
                         old: datetime.time | None) -> None:
        ...
```

### Available descriptors

One descriptor per declarative **input** entity type, each a thin wrapper over
the matching `create_*` method (same keyword arguments):

| Descriptor               | Creates via            | Notes                             |
| ------------------------ | ---------------------- | --------------------------------- |
| `ServEntSensorDef`       | `create_sensor`        | Read-only; no `on_change`         |
| `ServEntBinarySensorDef` | `create_binary_sensor` | Read-only; no `on_change`         |
| `ServEntSwitchDef`       | `create_switch`        | `on_change`                       |
| `ServEntNumberDef`       | `create_number`        | `mode` positional; `on_change`    |
| `ServEntSelectDef`       | `create_select`        | `options` positional; `on_change` |
| `ServEntTextDef`         | `create_text`          | `on_change`                       |
| `ServEntDateDef`         | `create_date`          | `on_change`                       |
| `ServEntTimeDef`         | `create_time`          | `on_change`                       |
| `ServEntDatetimeDef`     | `create_datetime`      | `on_change`                       |

Import them from `domovoy.plugins.servents.descriptors`.

### Key behaviours

- **Created before `initialize()`, concurrently.** The framework collects the
  descriptors and creates all of them with `asyncio.gather` before your
  `initialize()` runs. Reading a declared attribute in `__init__` (before
  creation) raises a clear error.
- **`on_change` by name or reference.** Pass a callable, or a **string** naming
  a
  method on your app (`on_change="on_enabled_changed"`). String / late-bound
  names are resolved against the instance at creation time, so bound methods
  work. The callback receives the same typed `(new, old)` values as the
  imperative `on_change`.
- **Inheritance-friendly.** A subclass inherits its parents' declarations and
  can add more. Redeclaring the same attribute name **replaces** the inherited
  descriptor (most-derived wins). Rebinding the name to a plain value drops the
  declaration.
- **Failure semantics.** If any declared entity fails to create, the app enters
  `FAILED` with an error naming the offending descriptor (its attribute name and
  `servent_id`) — identical to an exception raised inside `initialize()`. Entities
  that were created before the failure are still bound and inventoried.
- **Reload-safe.** Declarations live on the class; the created wrapper is bound
  per instance, so a hot reload starts from a clean slate and never duplicates
  entities. Declarative entities participate in availability,
  inventory, and cleanup exactly like imperatively-created ones.
- **The imperative API is still there.** Declarations are sugar over `create_*`;
  mix them freely, and use `create_*` inside `initialize()` for anything
  dynamic (or for controllable command/ack entities — light, cover, fan,
  climate, lock, valve, siren — which remain imperative).

## Diagnostic Entities

Add a reload button for debugging:

```python
async def initialize(self) -> None:
    # Creates a "Restart App" button with diagnostic category
    await self.servents.enable_reload_button()
```

## Entity Categories

Control how entities appear in Home Assistant:

```python
# Config entities (shown in device config)
await self.servents.create_number(
    ...,
    entity_category="config",
)

# Diagnostic entities (shown in diagnostics)
await self.servents.create_sensor(
    ...,
    entity_category="diagnostic",
)
```

## Best Practices

The recommendations below summarize reliable usage patterns.

### Wait for Entity Creation

By default, `wait_for_creation=True` ensures the entity exists in HA before
continuing. If you don't `await` the code might try to use the entity before
Home Assistant has registered it.

```python
# Waits for HA to register the entity
sensor = await self.servents.create_sensor(...)

# Skip waiting (for faster startup, but entity may not exist yet)
sensor = await self.servents.create_sensor(
    ...,
    creation_config=ExtraConfig(wait_for_creation=False),
)
```

### Use Descriptive IDs

```python
# Good - clear and descriptive
servent_id="hvac_temperature_setpoint"

# Bad - too generic
servent_id="temp"
```

### Listen to Your Own Entities

React when users change your entities in HA. The simplest way is the
`on_change=` kwarg on `create_switch`, `create_number`, `create_select`, and
`create_text` — callbacks receive `(new, old)` values already parsed to the
entity's type (`bool` for switch, `float` for number, `str` for select/text;
`old` is `None` when the previous state was unknown):

```python
async def initialize(self) -> None:
    self.mode_select = await self.servents.create_select(
        servent_id="mode",
        name="Mode",
        options=["Auto", "Manual", "Off"],
        on_change=self.on_mode_changed,
    )

    self.target_temp = await self.servents.create_number(
        servent_id="target_temp",
        name="Target Temperature",
        mode="slider",
        min_value=15,
        max_value=25,
        on_change=self.on_target_changed,
    )

async def on_mode_changed(self, new: str | None, old: str | None) -> None:
    self.log.info("Mode changed to: {mode}", mode=new)

async def on_target_changed(self, new: float | None, old: float | None) -> None:
    self.log.info("Target temperature: {temp}", temp=new)
```

You can also register (additional) listeners after creation via the wrapper:

```python
# immediate=True fires once with the current state; oneshot=True fires only once
self.mode_select.on_change(self.on_mode_changed, immediate=False, oneshot=False)
```

Listeners registered this way go through the app's callbacks plugin, so the
engine cancels them automatically when the app terminates or hot-reloads. To
stop listening earlier, call `entity.cancel_on_change_callbacks()`.

For access to the raw (unparsed) state values or attribute changes, the manual
`listen_state` pattern still works:

```python
self.callbacks.listen_state(
    self.mode_select.get_entity_id(),
    self.on_mode_changed_raw,
)

async def on_mode_changed_raw(self, new: HassValue) -> None:
    self.log.info("Mode changed to: {mode}", mode=new)
```

## Entity Removal and Orphan Cleanup

ServEnt entities persist in Home Assistant across restarts, which is usually
what you want. But two scenarios create "ghost" entities:

1. **Renamed servent_id** — the old entity stays in HA after you change the id.
   To rename *without* losing history, use the migration declaration below
   ([Renaming a servent_id](#renaming-a-servent_id)) instead of
   cleaning up and re-creating.
2. **Deleted apps** — entities from apps you removed live on in HA.

Domovoy exposes two APIs to deal with these: one per-device and one
per-entity.

### Device-level cleanup

`cleanup_orphaned_devices()` wraps the existing `servents.cleanup_devices`
Home Assistant service, which removes every ServEnts **device** not re-created
during the current HA session.

Always start with a dry run to see what would be removed:

```python
async def initialize(self) -> None:
    # Dry run (default): lists orphans without removing anything
    orphans = await self.servents.cleanup_orphaned_devices(dry_run=True)
    for o in orphans:
        self.log.info(
            "Orphan: {entity_id} (servent_id={sid})",
            entity_id=o["entity_id"],
            sid=o["servent_id"],
        )

    # Execute cleanup only when you are sure
    if some_condition:
        await self.servents.cleanup_orphaned_devices(dry_run=False)
```

The report is a list of dicts:

| Key          | Type          | Description                                   |
| ------------ | ------------- | --------------------------------------------- |
| `entity_id`  | `str`         | HA entity id (e.g. `sensor.old_app_temp`)     |
| `servent_id` | `str \| None` | Unique servent id registered in the component |
| `platform`   | `str`         | Always `"servents"`                           |
| `unique_id`  | `str \| None` | HA entity registry unique_id                  |

You can also call the read-only reporter directly (without cleanup):

```python
# Never calls any service — safe to call at any time
orphans = self.servents.list_orphaned_servent_entities()
```

An entity is considered an orphan when it appears in the HA entity registry with
`platform="servents"` but its `servent_id` is **not** found in the state cache
(meaning no running app has re-created it in this session).

### Per-entity removal

`remove_entity(servent_id)` removes a single entity through the ServEnts
component's `servents.remove_entity` service. Pass the full prefixed
`servent_id` stored in HA, not the short id passed to `create_*`.

```python
# Remove a renamed/deprecated entity
try:
    await self.servents.remove_entity("my_app-old_temp_sensor")
except ServentNotFoundError:
    pass  # Already gone — idempotent

# Force-remove an entity still in this app's inventory
await self.servents.remove_entity("my_app-sensor", force=True)
```

Exceptions:

| Exception                    | When                                       |
| ---------------------------- | ------------------------------------------ |
| `DomovoyHassNotEnabledError` | HA not configured                          |
| `ServentNotFoundError`       | servent_id not in registry or state cache  |
| `ServentRemovalError`        | entity is actively owned and `force=False` |

## Renaming a servent_id

A servent's `servent_id` becomes its Home Assistant entity-registry
**unique_id**. Change the `servent_id` and HA sees a brand-new entity: the old
one is orphaned and the new one starts with **no history, no customizations, no
area/label assignments**. For a temperature sensor that means losing years of
long-term statistics on a rename.

`previous_servent_ids` fixes this. It declares the entity's former id(s) so the
ServEnts component **migrates the existing registry entry's unique_id** to the
new one — the history follows the rename instead of being abandoned.

```python
from domovoy.plugins.servents import ExtraConfig

# You renamed servent_id "temp" -> "hvac_temperature".
# Declare the old id so history migrates instead of orphaning.
self.temperature = await self.servents.create_sensor(
    servent_id="hvac_temperature",
    name="HVAC Temperature",
    device_class="temperature",
    unit_of_measurement="°C",
    creation_config=ExtraConfig(previous_servent_ids=["temp"]),
)
```

### The workflow

Renaming is a two-deploy dance — declare, deploy, then remove the declaration:

1. **Rename + declare.** Change the `servent_id` to its new value and add
   `previous_servent_ids=["<old_id>"]` naming the id you renamed *from*.
2. **Deploy.** On the next `create_entity`, the component finds the old
   registry entry and rewrites its unique_id to the new one. History,
   customizations, and area/label assignments carry over. The entity keeps its
   HA `entity_id` unless you renamed it in HA yourself.
3. **Remove the declaration.** On your next edit, delete
   `previous_servent_ids`. Leaving it in place is **harmless** — after the
   migration the old id no longer exists, so the component treats the
   declaration as a no-op — but removing it keeps your code honest about the
   current state.

You can declare more than one previous id (e.g. after several renames) —
the component tries each until one resolves to a live registry entry:

```python
creation_config=ExtraConfig(previous_servent_ids=["temp", "old_hvac_temp"])
```

### Safe by construction

The declaration is **idempotent** and **never destructive from Domovoy's
side**. Domovoy only *asks* the component to migrate — it prefixes each
previous id with the app name exactly like the live `servent_id` (so the
component can rebuild the old unique_id `sensor-<app>-<old_id>`) and stages it
on the `create_entity` payload. It performs no registry writes itself. The
component enforces the guardrails:

| Situation                             | Component behavior                                    |
| ------------------------------------- | ----------------------------------------------------- |
| Old id present, new id absent         | Migrate the old registry entry's unique_id to the new |
| Old id absent (already migrated/gone) | No-op — nothing to migrate                            |
| **Both** old and new ids live         | **Refuse and log** — never delete either entity       |

The both-present refusal is the important safety property: if you accidentally
leave a live entity under the old id AND create a new one, the component will
not silently destroy either — it logs and leaves both in place for you to
resolve manually (usually via [orphan cleanup](#entity-removal-and-orphan-cleanup)
or `remove_entity`).

### Wire contract and component version note

`previous_servent_ids` rides the `servents.create_entity` payload and is
**only present when non-empty** (absence means "no migration"). The ids are
prefixed with the app name identically to `servent_id`. Because the component's
service schema accepts unknown keys (`extra=ALLOW_EXTRA`), a component version
without entity-migration support **silently ignores** the declaration — the rename
still works but produces a new entity (today's behavior), so no rename is worse
off than before. The migration becomes effective once the component ships the
matching support.

> **Renaming is not removal.** `previous_servent_ids` preserves history by
> re-pointing an existing entity. If you instead want the old entity *gone*
> (e.g. it was a mistake, not a rename), use
> [orphan cleanup or `remove_entity`](#entity-removal-and-orphan-cleanup).
