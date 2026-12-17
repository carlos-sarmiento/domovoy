---
description:
  Add scheduling callbacks, timers, event listeners, and webhook endpoints to a
  domovoy app. Use when adding periodic tasks, daily schedules, one-shot timers,
  event handling, or HTTP webhook receivers.
metadata:
  author: Carlos
  version: "1.0.0"
  when:
    "When user wants to add scheduling, timers, periodic tasks, event listeners,
    or webhook endpoints to a domovoy app"
  examples:
    - "Run this every 5 minutes"
    - "Add a daily task at 8am"
    - "Schedule something at sunset"
    - "Listen for an event"
    - "Run once after 30 seconds"
    - "Add a webhook endpoint"
    - "Receive HTTP requests"
  keywords:
    - domovoy
    - callback
    - schedule
    - timer
    - cron
    - event
    - periodic
    - webhook
    - http
    - endpoint
name: domovoy-add-callback
---

# Skill: Add Callbacks to Domovoy App

Use this skill to add callback patterns to Domovoy apps.

## When to Use

Use this skill when adding any kind of scheduled task, timer, or event listener
to an existing domovoy app.

## How to Use

The workflow below describes the standard usage pattern.

### Step 1: Identify the Callback Type

Ask the user what kind of scheduling they need:

| Type           | Method                   | Use Case                                          |
| -------------- | ------------------------ | ------------------------------------------------- |
| Periodic       | `run_every`              | Run at fixed intervals (every 5 min, every hour)  |
| Daily          | `run_daily`              | Run once per day at a specific time               |
| Hourly         | `run_hourly`             | Run once per hour                                 |
| One-shot delay | `run_in`                 | Run once after a delay                            |
| Specific time  | `run_at`                 | Run once at an exact datetime                     |
| Once at time   | `run_once`               | Run once today at a specific time                 |
| Minutely       | `run_minutely`           | Run every minute                                  |
| Secondly       | `run_secondly`           | Run every second                                  |
| Sun event      | `run_daily_on_sun_event` | Run at sunrise/sunset with optional offset        |
| Event listener | `listen_event`           | React to fired events                             |
| Webhook        | `listen_webhook`         | Receive HTTP POST requests from external services |

### Step 2: Read the Target App

Always read the existing app file before modifying. Understand:

- What plugins/imports are already used
- The existing `initialize()` method
- Whether `Interval` is already imported

### Step 3: Add the Callback

Add the callback registration in `initialize()` and the handler method on the
class.

## Callback Reference

The reference below summarizes available callback helpers.

### Periodic: `run_every`

```python
from domovoy.applications.types import Interval

async def initialize(self) -> None:
    self.callbacks.run_every(
        Interval(minutes=5),       # interval
        self._on_tick,             # callback
        start="now",               # optional: "now" (default) or "HH:MM:SS"
    )

async def _on_tick(self) -> None:
    self.log.info("Tick")
```

### Daily: `run_daily`

```python
async def initialize(self) -> None:
    self.callbacks.run_daily(
        self._daily_task,
        "08:00:00",               # time string (HH:MM:SS), or "now"
    )

async def _daily_task(self) -> None:
    self.log.info("Daily task running")
```

### After Delay: `run_in`

```python
async def initialize(self) -> None:
    # Run once, 60 seconds from now
    self.callbacks.run_in(
        60,                        # seconds (int or float)
        self._delayed_task,
    )

async def _delayed_task(self) -> None:
    self.log.info("Delayed task fired")
```

### At Specific Time: `run_at`

```python
from datetime import datetime

async def initialize(self) -> None:
    target = datetime(2025, 6, 15, 12, 0, 0)
    self.callbacks.run_at(
        self._scheduled_task,
        target,
    )

async def _scheduled_task(self) -> None:
    self.log.info("Scheduled task fired")
```

### Hourly: `run_hourly`

```python
async def initialize(self) -> None:
    self.callbacks.run_hourly(
        self._hourly_task,
        start="now",               # optional
    )
```

### Sun Events: `run_daily_on_sun_event`

```python
from domovoy.applications.types import Interval

async def initialize(self) -> None:
    # Run 30 minutes before sunset
    self.callbacks.run_daily_on_sun_event(
        self._on_sunset,
        "sunset",                  # "sunrise" or "sunset"
        delta=Interval(minutes=-30),  # negative = before, positive = after
    )

    # Run at sunrise
    self.callbacks.run_daily_on_sun_event(
        self._on_sunrise,
        "sunrise",
    )

async def _on_sunset(self) -> None:
    self.log.info("Near sunset")
```

### Event Listener: `listen_event`

```python
async def initialize(self) -> None:
    self.callbacks.listen_event(
        "my_custom_event",         # event name (str or list[str])
        self._on_event,
        oneshot=False,             # if True, fires only once
    )

# Flexible signatures - include only params you need:
async def _on_event(self) -> None:
    pass

async def _on_event(self, event_name: str) -> None:
    pass

async def _on_event(self, event_name: str, data: dict) -> None:
    pass
```

### Webhook: `listen_webhook`

```python
from dataclasses import dataclass
from serde import deserialize
from domovoy.plugins.callbacks.webhook_data import WebhookBody, WebhookData, WebhookResponseValue


@deserialize
@dataclass
class MyPayload(WebhookBody):
    action: str
    value: int


async def initialize(self) -> None:
    self.callbacks.listen_webhook(
        "my-endpoint",          # path (URL: /apps/{app_name}/my-endpoint)
        self._on_webhook,       # callback
        MyPayload,              # body type (must inherit WebhookBody)
    )

# Fire-and-forget (returns 204 immediately, runs async):
async def _on_webhook(self, body: MyPayload) -> None:
    self.log.info("Received: {action}", action=body.action)

# Request-response (waits for result, returns 200 with JSON):
async def _on_webhook(self, body: MyPayload) -> WebhookResponseValue:
    return {"status": "ok", "action": body.action}
```

**Webhook body types** must:

1. Inherit from `WebhookBody`
2. Use `@deserialize` decorator from pyserde
3. Use `@dataclass` decorator

**Flexible callback signatures** - include only parameters you need:

| Parameter | Type             | Description                                            |
| --------- | ---------------- | ------------------------------------------------------ |
| `body`    | Your WebhookBody | Deserialized request body                              |
| `data`    | `WebhookData`    | Full request metadata (path, headers, query, raw_body) |
| `headers` | `dict[str, str]` | Request headers                                        |
| `query`   | `dict[str, str]` | Query string parameters                                |
| `path`    | `str`            | Webhook path                                           |

### Cancelling Callbacks

```python
async def initialize(self) -> None:
    self._timer_id = self.callbacks.run_every(
        Interval(minutes=1),
        self._tick,
    )

async def _stop_timer(self) -> None:
    self.callbacks.cancel_callback(self._timer_id)
```

## Interval Reference

```python
from domovoy.applications.types import Interval

Interval(seconds=30)
Interval(minutes=5)
Interval(hours=1)
Interval(days=1)
Interval(hours=1, minutes=30)  # 1h30m

# Convert to timedelta
td = Interval(hours=2).to_timedelta()

# Get total seconds
secs = Interval(minutes=5).total_seconds()  # 300.0

# Use in config
@dataclass(kw_only=True)
class MyConfig(AppConfigBase):
    poll_interval: Interval = field(default_factory=lambda: Interval(minutes=10))
```

## Callback Signatures

Domovoy callbacks have **flexible signatures** - only include parameters you
actually use. The framework inspects the signature and injects only the
requested arguments.

### Event callback parameters

| Parameter    | Type   | Description             |
| ------------ | ------ | ----------------------- |
| `event_name` | `str`  | Name of the fired event |
| `data`       | `dict` | Event payload data      |

### Scheduling callback parameters

Scheduling callbacks (run_every, run_daily, etc.) typically take no parameters:

```python
async def _on_tick(self) -> None:
    pass
```

## Rules

1. **Always register callbacks in `initialize()`** - this ensures proper cleanup
   on hot-reload
2. **Prefix private handlers with `_`** - e.g., `_on_tick`, `_check_status`
3. **Use `Interval` for durations** - never pass raw seconds to `run_every`
4. **Callbacks can be sync or async** - framework handles both, but prefer
   `async def`
5. **Store callback IDs** if you need to cancel them later
6. **Don't use `asyncio.sleep()`** - use `self.time.sleep_for(Interval(...))`
   instead
7. **Don't use `asyncio.create_task()`** - use callbacks plugin scheduling
   instead
8. **Exceptions in callbacks are logged but don't crash the app** - add your own
   error handling if you need retry logic
9. **Webhook body types MUST use `@deserialize` and `@dataclass`** and inherit
   from `WebhookBody`
10. **Return type determines webhook behavior**: `None` → fire-and-forget (204),
    non-`None` → request-response (200)
