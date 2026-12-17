# App Library

Domovoy ships a library of four ready-to-use automation app classes in
`domovoy/library/`. Import the class and its companion config dataclass, then
register via the normal `register_app()` call from your `*_apps.py` file.

The library ships **classes only** — no registrations are included. This lets
you use the same library class for multiple rooms or sensor combinations by
registering it several times with different configs.

```python
from domovoy.library import MotionActivatedLight, MotionActivatedLightConfig
from domovoy.applications.registration import register_app
from domovoy.applications.types import Interval

register_app(
    app_class=MotionActivatedLight,
    app_name="hall_motion_light",
    config=MotionActivatedLightConfig(
        motion_sensor=entities.binary_sensor.hall_motion,
        light=entities.light.hall,
        off_after=Interval(minutes=5),
    ),
)
```

---

## MotionActivatedLight

Turns one or more lights on when motion is detected and off after a
configurable delay. An optional lux gate suppresses turn-on when the ambient
brightness already exceeds a threshold.

### MotionActivatedLight behavior

1. When the motion sensor transitions to `"on"`: if the lux gate passes, call
   `light.turn_on` and (re)start the off timer.
2. When the motion sensor transitions to `"off"`: restart the off timer so
   the light stays on for `off_after` after the last detected motion.
3. When the off timer fires: call `light.turn_off`.

### MotionActivatedLight config reference

| Field            | Type                         | Default               | Description                                                |
| ---------------- | ---------------------------- | --------------------- | ---------------------------------------------------------- |
| `motion_sensor`  | `EntityID`                   | required              | Binary sensor that goes `"on"` when motion is detected.    |
| `light`          | `EntityID \| list[EntityID]` | required              | Light entity (or list of lights) to control.               |
| `off_after`      | `Interval`                   | `Interval(minutes=5)` | How long to leave the light on after motion stops.         |
| `only_below_lux` | `float \| None`              | `None`                | Skip turn-on when the lux sensor reads above this value.   |
| `lux_sensor`     | `EntityID \| None`           | `None`                | Lux sensor entity.  Required when `only_below_lux` is set. |

### MotionActivatedLight example

```python
from domovoy.library import MotionActivatedLight, MotionActivatedLightConfig
from domovoy.applications.registration import register_app
from domovoy.applications.types import Interval

# Basic — turn on hallway light on motion, off 5 minutes after last motion
register_app(
    app_class=MotionActivatedLight,
    app_name="hall_motion_light",
    config=MotionActivatedLightConfig(
        motion_sensor=entities.binary_sensor.hall_motion,
        light=entities.light.hall,
        off_after=Interval(minutes=5),
    ),
)

# With lux gate — only turn on when the room is dark
register_app(
    app_class=MotionActivatedLight,
    app_name="kitchen_motion_light",
    config=MotionActivatedLightConfig(
        motion_sensor=entities.binary_sensor.kitchen_motion,
        light=entities.light.kitchen,
        off_after=Interval(minutes=10),
        only_below_lux=300.0,
        lux_sensor=entities.sensor.kitchen_lux,
    ),
)

# Multiple lights
register_app(
    app_class=MotionActivatedLight,
    app_name="office_motion_lights",
    config=MotionActivatedLightConfig(
        motion_sensor=entities.binary_sensor.office_motion,
        light=[entities.light.office_desk, entities.light.office_overhead],
        off_after=Interval(minutes=15),
    ),
)
```

---

## DoorOpenAlert

Sends an actionable mobile notification when a door has been left open for
longer than a configurable threshold. The user can acknowledge the alert by
tapping an action button in the notification.

### DoorOpenAlert behavior

1. When the door sensor transitions to `"on"` (door opens): start the
   `open_for` timer.
2. When the door sensor transitions to `"off"` (door closes) before the timer
   fires: cancel the timer.
3. When the timer fires: send an actionable notification via `notifier.ask()`.
   The response (which action the user tapped) is logged.

### DoorOpenAlert config reference

| Field            | Type       | Default                      | Description                                                  |
| ---------------- | ---------- | ---------------------------- | ------------------------------------------------------------ |
| `door_sensor`    | `EntityID` | required                     | Binary sensor that is `"on"` when the door is open.          |
| `open_for`       | `Interval` | `Interval(minutes=5)`        | How long the door must be open before alerting.              |
| `notify_service` | `str`      | `"notify.mobile_app_phone"`  | HA mobile notify service (with or without `notify.` prefix). |
| `message`        | `str`      | `"Door has been left open."` | Notification body.                                           |
| `title`          | `str`      | `"Door Alert"`               | Notification title.                                          |
| `close_action`   | `str`      | `"Close it"`                 | Label for the close action button.                           |
| `ignore_action`  | `str`      | `"Ignore"`                   | Label for the dismiss action button.                         |
| `ask_timeout`    | `Interval` | `Interval(minutes=5)`        | How long to wait for a response before giving up.            |

### DoorOpenAlert example

```python
from domovoy.library import DoorOpenAlert, DoorOpenAlertConfig
from domovoy.applications.registration import register_app
from domovoy.applications.types import Interval

register_app(
    app_class=DoorOpenAlert,
    app_name="front_door_alert",
    config=DoorOpenAlertConfig(
        door_sensor=entities.binary_sensor.front_door,
        open_for=Interval(minutes=5),
        notify_service="notify.mobile_app_phone",
        message="Front door has been left open.",
        title="Front Door",
    ),
)
```

---

## LeakAlert

Sends a (optionally critical) mobile push notification when a moisture or
water leak sensor detects a leak. A configurable cooldown prevents
notification spam when the sensor oscillates.

### LeakAlert behavior

1. When the moisture sensor transitions to `"on"` or `"wet"`: check the
   cooldown. If outside the cooldown window, send a notification.
2. Subsequent transitions within the cooldown window are suppressed.

### LeakAlert config reference

| Field             | Type       | Default                     | Description                                                  |
| ----------------- | ---------- | --------------------------- | ------------------------------------------------------------ |
| `moisture_sensor` | `EntityID` | required                    | Sensor that is `"on"` or `"wet"` when a leak is detected.    |
| `notify_service`  | `str`      | `"notify.mobile_app_phone"` | HA mobile notify service (with or without `notify.` prefix). |
| `message`         | `str`      | `"Water leak detected!"`    | Notification body.                                           |
| `title`           | `str`      | `"Leak Alert"`              | Notification title.                                          |
| `critical`        | `bool`     | `True`                      | Use iOS critical alert and Android high-priority push.       |
| `cooldown`        | `Interval` | `Interval(hours=1)`         | Minimum time between repeated alerts for this sensor.        |

### LeakAlert example

```python
from domovoy.library import LeakAlert, LeakAlertConfig
from domovoy.applications.registration import register_app
from domovoy.applications.types import Interval

register_app(
    app_class=LeakAlert,
    app_name="kitchen_leak",
    config=LeakAlertConfig(
        moisture_sensor=entities.binary_sensor.kitchen_moisture,
        message="Kitchen water leak detected!",
        critical=True,
        cooldown=Interval(hours=1),
    ),
)

# Multiple rooms: register once per sensor
register_app(
    app_class=LeakAlert,
    app_name="bathroom_leak",
    config=LeakAlertConfig(
        moisture_sensor=entities.binary_sensor.bathroom_moisture,
        message="Bathroom water leak detected!",
    ),
)
```

---

## BatteryMonitor

Periodically checks a list of battery sensors and sends a push notification for
any that fall below a configurable threshold. A per-entity cooldown prevents
daily spam when a device is just barely below threshold.

### BatteryMonitor behavior

1. Every `check_interval`, read each sensor in `sensors`.
2. For each sensor at or below `threshold`: if the per-entity cooldown has
   elapsed (or this is the first alert), send a notification.
3. Per-entity cooldown is tracked in memory; it resets on app restart.

### BatteryMonitor config reference

| Field                 | Type             | Default                     | Description                                                  |
| --------------------- | ---------------- | --------------------------- | ------------------------------------------------------------ |
| `sensors`             | `list[EntityID]` | required                    | Battery sensor entities (numeric 0–100).                     |
| `threshold`           | `float`          | `20.0`                      | Alert when a battery reads at or below this percentage.      |
| `notify_service`      | `str`            | `"notify.mobile_app_phone"` | HA mobile notify service (with or without `notify.` prefix). |
| `check_interval`      | `Interval`       | `Interval(hours=6)`         | How often to check all sensors.                              |
| `cooldown_per_entity` | `Interval`       | `Interval(hours=24)`        | Minimum time between repeated alerts for the same entity.    |

### BatteryMonitor example

```python
from domovoy.library import BatteryMonitor, BatteryMonitorConfig
from domovoy.applications.registration import register_app
from domovoy.applications.types import Interval

register_app(
    app_class=BatteryMonitor,
    app_name="battery_monitor",
    config=BatteryMonitorConfig(
        sensors=[
            entities.sensor.front_door_sensor_battery,
            entities.sensor.motion_hall_battery,
            entities.sensor.motion_kitchen_battery,
            entities.sensor.window_bedroom_battery,
        ],
        threshold=20.0,
        check_interval=Interval(hours=6),
        cooldown_per_entity=Interval(hours=24),
    ),
)
```
