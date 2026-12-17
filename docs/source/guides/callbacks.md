# Callbacks Plugin Guide

The callbacks plugin provides event listening and scheduling functionality.

## Event Listening

The subsections below expand on this topic.

### Listen to State Changes

React when an entity's state changes:

```python
from domovoy.plugins.hass.types import HassValue

async def initialize(self) -> None:
    self.callbacks.listen_state(
        self.config.entity_id,
        self.on_state_change,
        immediate=True,  # Call immediately with current state
    )

async def on_state_change(self, new: HassValue) -> None:
    self.log.info("State changed to: {state}", state=new)
```

### Flexible Callback Signatures

Callbacks only receive the parameters they declare:

```python
# Minimal - just the new value
async def on_change(self, new: HassValue) -> None:
    pass

# Include old value
async def on_change(self, old: HassValue, new: HassValue) -> None:
    pass

# Full signature
async def on_change(self, entity_id: EntityID, attribute: str, old: HassValue, new: HassValue) -> None:
    pass
```

### Listen to Attributes

Monitor specific attributes instead of state:

```python
self.callbacks.listen_attribute(
    entity_id,
    "brightness",  # attribute name
    self.on_brightness_change,
)
```

### State Transition Filters (`to=` / `from_=` / `for_=`)

`listen_state`, `listen_attribute`, and their `_extended` variants accept three
optional filter kwargs so you can stop hand-rolling `if new != "on": return`
boilerplate and, crucially, express "has held for N minutes" without a manual
sleep-and-recheck (which is wrong under flapping and leaks a coroutine per
trigger).

```python
from domovoy.applications.types import Interval

self.callbacks.listen_state(
    self.hass.entities.binary_sensor.garage_door,
    self.on_left_open,
    to="on",                     # only fire on transitions INTO "on"
    from_=("off", "closed"),     # optional: restrict the origin state
    for_=Interval(minutes=5),    # the matching value must hold for 5 minutes
)

async def on_left_open(self, entity_id, new) -> None:
    await self.notify("Garage door has been open for 5 minutes")
```

Semantics:

- **`to=`** — fire only when the new value is (one of) the given value(s). Accepts
  a scalar (`"on"`) or a tuple/list (`("heat", "cool")`).
- **`from_=`** — additionally restrict the origin: fire only when the old value
  is (one of) the given value(s). Both constraints are ANDed, mirroring Home
  Assistant's `to:` / `from:`.
- **`for_=`** — HA-style stable-state hold. On a matching transition a timer is
  armed; the callback fires **only** if the value still matches when the timer
  expires. Any change away before then cancels the pending fire, and a change to
  another matching value restarts the countdown. Accepts an `Interval`, a
  `datetime.timedelta`, or a parseable string like `"5m"` / `"1h30m"` / `"90s"`.

Values compare (with `==`) against the exact value delivered to the callback —
for `listen_state` that is the raw state string (`"on"`, `"23.5"`), and for
`listen_attribute` it is the attribute value. Write your filter values in that
same shape (`to="23.5"`, not `to=23.5`, for a numeric sensor state).

Filtered-out transitions do **not** count as invocations (they never increment
`times_called`), but they leave a `skipped_filtered` breadcrumb in the callback
history so you can still answer "why didn't it fire?". Active filters and any
pending stable-state timers are surfaced in the callback `description` field
shown by the GraphQL API and the MCP `list_callbacks` tool
(e.g. `to='on', for_=300s (1 pending)`).

`for_` timers are owned by the app and are cancelled automatically on app
termination or hot reload — nothing leaks across a reload. Filters are fully
backward-compatible: omitting all three leaves existing listeners on exactly
their previous behavior.

### Rate Controls (`debounce=` / `throttle=` / `cooldown=`)

Chatty sensors (power meters, illuminance, double-reporting Zigbee buttons)
make raw listeners fire in bursts. Instead of keeping `self._last_fired`
timestamps or sleep-and-recheck loops, `listen_state`, `listen_attribute`, and
their `_extended` variants accept one of three rate-control kwargs.
Each accepts an `Interval`, a `datetime.timedelta`, or a
parseable string like `"5s"` / `"1m30s"`.

```python
from domovoy.applications.types import Interval

# Trailing edge: fire once, 5s after the burst settles, with the LAST value.
self.callbacks.listen_state(
    power_sensor,
    self.on_power_change,
    debounce=Interval(seconds=5),
)

# Leading edge: fire immediately, then suppress for 30s.
self.callbacks.listen_state(
    doorbell,
    self.on_ring,
    throttle=Interval(seconds=30),
)

# cooldown= is an alias for throttle semantics — use it when the intent reads
# better as "enforce a minimum gap between reactions".
self.callbacks.listen_state(
    leak_sensor,
    self.notify_leak,
    to="on",
    cooldown=Interval(minutes=10),
)
```

Semantics:

- **`debounce=`** — **trailing edge**. A matching transition arms (or re-arms) a
  settle timer; the callback fires **once**, after the window of quiet, with the
  **last** event's values. Every new matching transition before expiry resets
  the countdown, so a continuous burst delays the fire until it actually stops.
- **`throttle=`** — **leading edge**. The **first** matching transition invokes
  the callback immediately and opens a suppression window; transitions inside
  the window are dropped and do **not** extend it. The next transition after the
  window elapses fires immediately again — at most one fire per window.
- **`cooldown=`** — alias for `throttle` semantics (leading edge + silence
  window). Identical behavior, separate name for intent readability.

The three are **mutually exclusive with each other** — supplying more than one
raises `DomovoySchedulerError` at registration. They **compose freely** with
`to=` / `from_=` / `for_=`: the filter and stable-state stages run first, so a
rate control only ever sees transitions that already matched your filters (a
rejected transition never opens a throttle window or resets a debounce timer).
With `for_= + debounce=`, the value must first hold for the `for_` duration and
the resulting fire is then debounced.

Suppressed and coalesced transitions do not increment `times_called`; they
record a `skipped_filtered` breadcrumb in the callback history explaining which
rate control dropped them. The active rate control (and a pending debounce
settle timer or an open throttle window) is surfaced in the callback
`description` shown by GraphQL/MCP (e.g. `to='on', debounce=5s (pending)`).

Debounce settle timers are owned by the app wrapper and cancelled automatically
on app termination or hot reload — a pending trailing fire never leaks across a
reload. Throttle/cooldown keep no timers at all (pure window arithmetic on the
plugin clock).

### Condition Guards (`when=`)

Every listener and scheduler accepts a `when=` kwarg: a condition (or list of
conditions) evaluated **at fire time** after all filters and rate controls have
already passed. If the condition returns `False`, the callback is suppressed and
a `SKIPPED_FILTERED` record is written to the callback history. `times_called` is
**not** incremented on a suppressed fire.

```python
from domovoy.plugins.callbacks.conditions import (
    StateIs, NumericState, TimeBetween, SunIs,
    AllOf, AnyOf, Not, Predicate,
)

async def initialize(self) -> None:
    motion = self.hass.entities.binary_sensor.hallway_motion

    # Only turn lights on when someone is home AND it's night-time
    self.callbacks.listen_state(
        motion,
        self.lights_on,
        to="on",
        when=[
            StateIs(lambda: self.config.person, "home"),
            TimeBetween("21:00", "06:30"),   # wraps midnight
        ],
    )

    # Schedule a poll every 5 min only while plug is on
    plug = self.hass.entities.switch.coffee_plug
    self.callbacks.run_every(
        "5m",
        self.poll_plug_power,
        when=StateIs(plug, "on"),
    )
```

#### Built-in Conditions

| Class                               | Description                                                               |
| ----------------------------------- | ------------------------------------------------------------------------- |
| `StateIs(eid, *states)`             | True when entity raw state equals any of the given strings                |
| `NumericState(eid, above=, below=)` | True when numeric state is in the half-open (above, below) range          |
| `TimeBetween(start, end)`           | True when wall-clock time is in window; wraps midnight if start > end     |
| `SunIs(state)`                      | True when `sun.sun` matches state (`"above_horizon"` / `"below_horizon"`) |
| `AllOf(*conds)`                     | True when **all** conditions pass (implicit AllOf for list `when=`)       |
| `AnyOf(*conds)`                     | True when **any** condition passes                                        |
| `Not(cond)`                         | Negates a condition                                                       |
| `Predicate(func)`                   | Wraps any zero-argument sync or async callable                            |

`StateIs` and `NumericState` accept either a concrete `EntityID` or a
zero-argument callable (e.g. `lambda: self.config.plug`) so they work in
declarative decorators where `self` is not available at class-definition time.

#### Pipeline Ordering

The evaluation pipeline runs in this order:

1. `to=` / `from_=` filter — `SKIP` if fails
2. `for_=` stable-state hold — `DEFER` until stable
3. `debounce=` / `throttle=` / `cooldown=` rate controls — `SKIP` if suppressed
4. `when=` guard (this stage) — `SKIPPED_FILTERED` if predicate returns `False`
5. Callback invocation

A rate-limited callback that then fails its guard **consumes no rate budget** —
the
guard runs last, so the throttle window opened by stage 3 is left open even if
stage 4 suppresses the user callback. If you want the rate budget to count only
guarded-through firings, put the guard logic inside the callback body itself.

#### Imperative Check via `self.conditions`

Every app has a `conditions` plugin for one-off guard evaluation:

```python
from domovoy.plugins.callbacks.conditions import SunIs, StateIs, AllOf

async def some_method(self) -> None:
    if await self.conditions.check(SunIs("below_horizon")):
        await self.hass.services.light.turn_on(entity_id=self.config.lamp)

    if await self.conditions.check(
        AllOf(StateIs(self.config.person, "home"), Not(SunIs("above_horizon")))
    ):
        self.log.info("Home and dark outside")
```

### Listen to Events

Subscribe to Home Assistant events:

```python
async def initialize(self) -> None:
    self.callbacks.listen_event(
        "zwave_js_value_notification",
        self.on_zwave_event,
    )

async def on_zwave_event(self, event_name: str, data: dict) -> None:
    self.log.info("Received event: {name}", name=event_name)
```

### One-Shot Callbacks

Use `oneshot=True` to automatically unsubscribe after first trigger:

```python
self.callbacks.listen_state(
    entity_id,
    self.on_first_change,
    oneshot=True,
)
```

## Scheduling

The subsections below expand on this topic.

### Run at Specific Time

```python
import datetime

# Run at 8:00 AM every day
self.callbacks.run_daily(self.morning_routine, "08:00:00")

# Using datetime.time
self.callbacks.run_daily(self.morning_routine, datetime.time(8, 0, 0))
```

### Weekday-Aware Scheduling

Use `days=` to restrict a daily schedule to specific weekdays. APScheduler
handles the day-of-week constraint natively so excluded days are **never woken
up** — no runtime guard inside the callback is needed:

```python
# Wake-up routine only on weekdays
self.callbacks.run_daily(
    self.wake_up,
    time="07:00",
    days=["mon", "tue", "wed", "thu", "fri"],
)

# Medication reminder twice a day, every day
# (multi-time: returns a list of two callback ids)
ids = self.callbacks.run_daily(self.meds_reminder, time=["08:00", "20:00"])

# Medication reminder weekday mornings only (combined days + multi-time)
ids = self.callbacks.run_daily(
    self.meds_reminder,
    time=["08:00", "20:00"],
    days=["mon", "tue", "wed", "thu", "fri"],
)
```

**`days=` accepts:**

- 3-letter abbreviations: `"mon"`, `"tue"`, `"wed"`, `"thu"`, `"fri"`, `"sat"`,
  `"sun"`
- Full English names: `"monday"`, `"tuesday"`, etc. (case-insensitive)
- Numeric strings (Monday = 0): `"0"` through `"6"`
- A comma-separated string: `"mon,wed,fri"`

**`time=[...]` multi-time:** passing a list of times registers one callback per
time and returns a `list[str]` of callback ids. Each id can be cancelled
independently. Passing a single string or `datetime.time` still returns a
single `str` id (backwards compatible).

Invalid `days=` values raise `DomovoySchedulerError` immediately at
registration — before any job is scheduled.

### Cron-Style Scheduling

`run_cron()` is the full cron escape hatch for complex schedules. It accepts a
standard **5-field crontab expression** and evaluates it in the configured
timezone so DST wall-clock semantics are preserved:

```python
# Every 15 minutes during work hours on weekdays
self.callbacks.run_cron("*/15 8-18 * * 1-5", self.poll_office_sensor)

# 7:00 AM weekday mornings
self.callbacks.run_cron("0 7 * * mon-fri", self.morning_brief)

# Midnight on the 1st of every month
self.callbacks.run_cron("0 0 1 * *", self.monthly_report)
```

**Supported 5-field crontab syntax:**

```text
 minute  hour  day-of-month  month  day-of-week
   *       *         *          *        *
```

| Field        | Range          | Notes                             |
| ------------ | -------------- | --------------------------------- |
| minute       | 0-59           |                                   |
| hour         | 0-23           |                                   |
| day-of-month | 1-31           |                                   |
| month        | 1-12           | Also accepts `jan`-`dec`          |
| day-of-week  | 0-6 or mon-sun | 0=Monday (APScheduler convention) |

Special tokens: `*` (every unit), `*/n` (every n-th unit), `a-b` (range),
`a,b` (list).

An invalid or malformed expression raises `DomovoySchedulerError` immediately
at registration time — the app enters FAILED state before any job is scheduled.

`run_cron()` returns a single `str` callback id which can be cancelled with
`cancel_callback()`.

**DST note:** the trigger is evaluated in the configured timezone. If a cron
expression maps to a non-existent wall-clock time (the skipped hour during
spring-forward), APScheduler skips that occurrence and fires at the next
matching time.

### Run After Delay

```python
from domovoy.applications.types import Interval

# Run once after 5 minutes
self.callbacks.run_in(Interval(minutes=5), self.delayed_task)

# Using multiple units
self.callbacks.run_in(Interval(hours=1, minutes=30), self.delayed_task)
```

### Run at Specific DateTime

```python
import datetime

run_time = datetime.datetime(2024, 12, 25, 8, 0, 0)
self.callbacks.run_at(self.christmas_morning, run_time)
```

### Recurring Intervals

```python
# Run every 10 minutes starting now
self.callbacks.run_every(
    Interval(minutes=10),
    self.periodic_check,
    "now",  # start immediately
)

# Run every hour starting at next hour
self.callbacks.run_every(
    Interval(hours=1),
    self.hourly_task,
    datetime.time(0, 0, 0),
)
```

### Sun Events

Schedule based on sunrise/sunset:

```python
from domovoy.applications.types import Interval

# Run at sunset
self.callbacks.run_daily_on_sun_event(
    self.sunset_routine,
    "sunset",
)

# Run 30 minutes before sunrise
self.callbacks.run_daily_on_sun_event(
    self.pre_dawn_routine,
    "sunrise",
    Interval(minutes=-30),  # negative = before
)

# Run 1 hour after sunset
self.callbacks.run_daily_on_sun_event(
    self.evening_routine,
    "sunset",
    Interval(hours=1),
)
```

Available sun events:

- `dawn` - Civil dawn
- `sunrise` - Sunrise
- `noon` - Solar noon
- `sunset` - Sunset
- `dusk` - Civil dusk

### Convenience Scheduling

Shorthand methods for common intervals:

```python
# Run every hour
self.callbacks.run_hourly(self.hourly_task)
self.callbacks.run_hourly(self.hourly_task, "now")  # start immediately

# Run every minute
self.callbacks.run_minutely(self.minute_task)

# Run every second (use with caution)
self.callbacks.run_secondly(self.second_task)

# Run once at a specific time today (or tomorrow if time has passed)
self.callbacks.run_once(datetime.time(14, 30), self.afternoon_task)
```

These are convenience wrappers around `run_every()` and `run_at()`:

| Method           | Equivalent                                        |
| ---------------- | ------------------------------------------------- |
| `run_hourly()`   | `run_every(Interval(hours=1), callback, start)`   |
| `run_minutely()` | `run_every(Interval(minutes=1), callback, start)` |
| `run_secondly()` | `run_every(Interval(seconds=1), callback, start)` |
| `run_once()`     | `run_at()` with today's date at the given time    |

### Late and overlapping runs

A scheduled run that starts late still runs. If the event loop is blocked
past a job's due time (typically by another callback doing blocking I/O),
the job runs as soon as the loop is free; a backlog of missed runs collapses
into one. A job never overlaps itself: if a run is still in flight when the
next one is due, that run is skipped. The first skip during each long run is
logged as a warning on the app and recorded as `skipped_overlap` in the callback
history; further ticks skipped by the same run are not repeated.

Callbacks share one event loop, so never block it. Use `await` for I/O
(`asyncio.open_connection`, `self.http`) or `self.utils.run_in_executor` for
blocking libraries. A synchronous `socket.connect` or `time.sleep` in one app
delays every other app's callbacks. The [loop monitor](loop-monitor.md)
reports such calls with the app and line responsible.

## Webhooks

For handling incoming HTTP requests from external services, see the
[Webhooks Guide](webhooks.md).

## Canceling Callbacks

All callback registration methods return a callback ID:

```python
async def initialize(self) -> None:
    self.callback_id = self.callbacks.run_every(
        Interval(minutes=5),
        self.check_status,
        "now",
    )

async def stop_checking(self) -> None:
    self.callbacks.cancel_callback(self.callback_id)
```

## Timer Handles

`run_in` / `run_at` return an opaque `str` id and are fire-and-forget. For the
classic "restart the countdown on every event" pattern (motion lights, "door
left open", auto-away), use `callbacks.timer()`, which returns a **`TimerHandle`**
you can restart, cancel, extend, and inspect — with no manual callback-id
bookkeeping.

```python
from domovoy.applications.types import Interval

async def initialize(self) -> None:
    # Armed immediately; fires 10 min from now unless restarted first.
    self.off_timer = self.callbacks.timer(
        Interval(minutes=10),
        self.turn_off_lights,
    )
    self.callbacks.listen_state(self.config.motion, self.on_motion, to="on")

async def on_motion(self) -> None:
    await self.hass.services.light.turn_on(entity_id=self.config.lights)
    self.off_timer.restart()  # (re)arms the 10-minute countdown

async def turn_off_lights(self) -> None:
    await self.hass.services.light.turn_off(entity_id=self.config.lights)
```

### Timer API

| Member                   | Description                                                                  |
| ------------------------ | ---------------------------------------------------------------------------- |
| `timer.start()`          | Arm a fresh countdown (alias of `restart()`). Returns the handle.            |
| `timer.restart()`        | Replace any pending job with a fresh countdown; re-arms a spent timer.       |
| `timer.cancel()`         | Cancel a pending timer. No-op if it already fired or is inactive.            |
| `timer.extend(Interval)` | Push the pending fire time later. Raises if the timer is not pending.        |
| `timer.is_active`        | `bool` — `True` while a job is pending and has not yet fired.                |
| `timer.fires_at`         | `datetime \| None` — when it will next fire (or `None` if not pending).      |
| `timer.remaining`        | `timedelta \| None` — time left before firing, clamped to zero, else `None`. |
| `timer.callback_id`      | `str \| None` — the underlying scheduler id while pending, else `None`.      |

### Idempotency

The handle absorbs the edge cases you would otherwise hand-roll:

- **Cancel after fire is a no-op.** Once a timer fires, `cancel()` does nothing
  (it does not flip the state or raise).
- **Restart replaces the pending job.** Calling `restart()` cancels the current
  countdown and starts a new one; only ever one job is pending.
- **Extend after fire raises.** `extend()` is only valid while the timer is
  pending — extending a fired or cancelled timer raises `DomovoyTimerError`. Use
  `restart()` to re-arm a spent timer instead.

Timer handles are owned by the app wrapper and auto-cancelled on app
termination/reload, exactly like every other callback — you never need to clean
them up in `finalize()`.

## Extended Callbacks

For advanced use cases, use `_extended` variants to pass extra arguments:

```python
async def initialize(self) -> None:
    for zone in self.config.zones:
        self.callbacks.listen_state_extended(
            zone.entity_id,
            self.on_zone_change,
            immediate=True,
            zone_name=zone.name,  # Extra kwarg passed to callback
        )

async def on_zone_change(
    self,
    entity_id: EntityID,
    attribute: str,
    old: HassValue,
    new: HassValue,
    zone_name: str,  # Receives the extra kwarg
) -> None:
    self.log.info("Zone {zone} changed", zone=zone_name)
```

## Best Practices

The recommendations below summarize reliable usage patterns.

### Use Interval for Time Durations

```python
from domovoy.applications.types import Interval

# Good
Interval(hours=1, minutes=30)
Interval(seconds=90)

# Also supported
Interval(days=1)
```

### Handle Multiple Entities

```python
# Listen to multiple entities with one callback
self.callbacks.listen_state(
    [entity_a, entity_b, entity_c],
    self.on_any_change,
)
```

### Immediate Execution

Use `immediate=True` to get the current state on startup:

```python
self.callbacks.listen_state(
    entity_id,
    self.on_state_change,
    immediate=True,  # Calls callback with current state immediately
)
```
