# Calendar Scheduling

Domovoy supports two calendar scheduling paths that let your automations react
to calendar events:

- **HA calendar path** — polls a Home Assistant `calendar.*` entity via the
  WebSocket API.
- **ICS path** — fetches any `.ics` URL directly (Google Calendar, iCloud,
  Nextcloud, etc.) without needing HA.

Both paths share the same `CalendarEvent` dataclass and the same
poll-then-arm timer architecture.

## CalendarEvent dataclass

```python
from domovoy.plugins.hass.calendar import CalendarEvent
```

| Field         | Type                | Description                                               |
| ------------- | ------------------- | --------------------------------------------------------- |
| `summary`     | `str`               | Event title                                               |
| `start`       | `datetime.datetime` | Always tz-aware (all-day events: midnight in config tz)   |
| `end`         | `datetime.datetime` | Always tz-aware                                           |
| `all_day`     | `bool`              | `True` when HA reported a date-only start                 |
| `description` | `str \| None`       | Optional description text                                 |
| `location`    | `str \| None`       | Optional location string                                  |
| `uid`         | `str \| None`       | Unique identifier (from ICS `UID` field or absent for HA) |

## HA calendar path

The Home Assistant calendar flow is described below.

### Fetching events once

```python
events = await self.hass.get_calendar_events(
    calendar=e.calendar.family,
    start=datetime.datetime.now(datetime.UTC),
    end=datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=1),
)
for event in events:
    self.log.info("Event: {summary} at {start}", summary=event.summary, start=event.start)
```

### Scheduling callbacks on calendar events

`self.callbacks.run_on_calendar_event` polls a HA calendar on a regular
interval and arms a one-shot timer for each upcoming event.

```python
async def initialize(self) -> None:
    self.callbacks.run_on_calendar_event(
        calendar=e.calendar.family,
        callback=self.on_event,
        lookahead=Interval(hours=24),   # look 24 h ahead (default)
        refresh=Interval(minutes=30),   # re-poll every 30 min (default)
    )

async def on_event(self, *, event: CalendarEvent) -> None:
    self.log.info("Calendar event starting: {summary}", summary=event.summary)
```

#### Home Assistant calendar parameters

| Parameter   | Type                                      | Default                | Description                                            |
| ----------- | ----------------------------------------- | ---------------------- | ------------------------------------------------------ |
| `calendar`  | `EntityID`                                | required               | The `calendar.*` entity to poll                        |
| `callback`  | `Callable`                                | required               | Called at event start; receives `event: CalendarEvent` |
| `offset`    | `Interval \| timedelta \| str \| None`    | `None`                 | Shift fire time relative to event start (+ or -)       |
| `match`     | `Callable[[CalendarEvent], bool] \| None` | `None`                 | Optional filter; only matching events are armed        |
| `lookahead` | `Interval \| timedelta \| str`            | `Interval(hours=24)`   | How far ahead to fetch events                          |
| `refresh`   | `Interval \| timedelta \| str`            | `Interval(minutes=30)` | How often to re-poll HA                                |

Returns the refresh timer callback ID (cancel it to stop the whole subscription).

#### Offset example — fire 15 minutes before the event

```python
self.callbacks.run_on_calendar_event(
    calendar=e.calendar.work,
    callback=self.prepare_for_meeting,
    offset=Interval(minutes=-15),
    match=lambda ev: "standup" in ev.summary.lower(),
)
```

#### Match filter example

```python
def _is_garbage_day(event: CalendarEvent) -> bool:
    return event.summary.lower() == "garbage day"

self.callbacks.run_on_calendar_event(
    calendar=e.calendar.household,
    callback=self.remind_garbage,
    match=_is_garbage_day,
    lookahead=Interval(days=2),
)
```

## ICS path (standalone)

Use `self.callbacks.listen_calendar` to subscribe to any public or
authenticated `.ics` URL. No Home Assistant needed.

```python
async def initialize(self) -> None:
    self.callbacks.listen_calendar(
        ics_url="https://calendar.google.com/calendar/ical/.../.../basic.ics",
        callback=self.on_event,
        lookahead=Interval(days=7),   # default
        refresh=Interval(minutes=30), # default
    )

async def on_event(self, *, event: CalendarEvent) -> None:
    self.log.info("ICS event: {summary}", summary=event.summary)
```

### Authenticated ICS URL via SecretRef

```python
from domovoy.core.services.secrets.secret_ref import SecretRef

async def initialize(self) -> None:
    self.callbacks.listen_calendar(
        ics_url=SecretRef("my_ics_url"),  # resolved from vault on each poll
        callback=self.on_event,
    )
```

#### ICS listener parameters

| Parameter   | Type                                      | Default                | Description                                            |
| ----------- | ----------------------------------------- | ---------------------- | ------------------------------------------------------ |
| `ics_url`   | `str \| SecretRef`                        | required               | ICS URL; `SecretRef` is resolved per poll              |
| `callback`  | `Callable`                                | required               | Called at event start; receives `event: CalendarEvent` |
| `offset`    | `Interval \| timedelta \| str \| None`    | `None`                 | Shift fire time relative to event start                |
| `match`     | `Callable[[CalendarEvent], bool] \| None` | `None`                 | Optional filter                                        |
| `lookahead` | `Interval \| timedelta \| str`            | `Interval(days=7)`     | How far ahead to fetch events                          |
| `refresh`   | `Interval \| timedelta \| str`            | `Interval(minutes=30)` | How often to re-fetch the ICS feed                     |

Returns the refresh poll callback ID.

### ICS features supported

- Timed events (`DTSTART;TZID=...` or UTC `Z` suffix)
- All-day events (`DTSTART;VALUE=DATE:YYYYMMDD`)
- Recurring events via `RRULE` (weekly, monthly, etc.), bounded to the
  `lookahead` window — no unbounded expansion
- `DURATION` instead of `DTEND`
- Malformed `VEVENT` components are logged and skipped without crashing

## Deduplication

Both paths track armed events by `(uid, start)` when a `UID` is present,
or `(summary, start)` otherwise. A second poll cycle will not re-arm an
event that is already scheduled. Once a timer fires, its dedup key is
removed so recurring events can be re-armed in a future poll cycle.

## Callback signature

The callback receives the `CalendarEvent` as the keyword argument `event`.
Include only the parameters you need:

```python
# Full signature
async def on_event(self, *, event: CalendarEvent) -> None: ...

# No arguments (only works if the callback accepts no kwargs)
async def on_event(self) -> None: ...
```
