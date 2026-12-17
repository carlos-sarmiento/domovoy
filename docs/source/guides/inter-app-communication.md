# Inter-App Communication

Domovoy apps often need to coordinate — one app detecting occupancy, another
adjusting lighting, a third logging to a dashboard. The only built-in option
before this feature was a round-trip through the **Home Assistant event bus**
(`hass.fire_event` / `callbacks.listen_event`), which fails silently in
HA-optional mode and pollutes the home's event log with internal signals.

Domovoy adds two lightweight mechanisms that stay entirely inside the
engine:

1. **Local event bus** — `self.apps.emit()` / `self.callbacks.listen_app_event()`
2. **App handles** — `self.apps.get(name)` for direct method calls

Both work in HA-optional / standalone mode and are completely invisible to Home
Assistant.

---

## Local Event Bus

The subsections below expand on this topic.

### Publishing

```python
class OccupancyApp(AppBase[OccupancyConfig]):
    async def initialize(self) -> None:
        self.callbacks.listen_state(self.config.pir_sensor, self._on_pir)

    async def _on_pir(self, *, new: str) -> None:
        occupied = new == "on"
        await self.apps.emit("occupancy_changed", {
            "room": self.config.room_name,
            "occupied": occupied,
        })
```

`emit(event, data)` publishes `data` (a plain `dict`) to all subscribers that
called `listen_app_event` for the same `event` name. When `data` is omitted it
defaults to `{}`.

### Subscribing

```python
class LightingApp(AppBase[LightingConfig]):
    async def initialize(self) -> None:
        self.callbacks.listen_app_event("occupancy_changed", self._on_occupancy)

    async def _on_occupancy(self, *, data: dict) -> None:
        room = data.get("room")
        occupied = data.get("occupied", False)
        if room == "kitchen":
            if occupied:
                await self.hass.services.light.turn_on(entity_id=self.config.kitchen_light)
            else:
                await self.hass.services.light.turn_off(entity_id=self.config.kitchen_light)
```

`listen_app_event` uses the same flexible callback signature convention as
`listen_event`: include only the keyword parameters you need (`event_name`,
`data`, or neither).

### Isolation guarantee

Local events travel on a reserved `domovoy.local:` namespace. A listener
registered with `callbacks.listen_event("occupancy_changed", ...)` (the HA-bus
path) will **not** fire when `apps.emit("occupancy_changed", ...)` is called.
This separation is unconditional — it does not depend on HA being enabled or
disabled.

### Cleanup

Listeners registered via `listen_app_event` go through the same callback
register as every other callback, so they are automatically cancelled when the
app is terminated or hot-reloaded. You can also cancel manually with
`cancel_callback(id)`, and the `oneshot=True` flag fires the listener once then
removes it:

```python
# Fire-once: app notified of first occupancy event, then unsubs automatically
self.callbacks.listen_app_event("occupancy_changed", self._on_first_occupancy, oneshot=True)
```

---

## App Handles

`self.apps.get(name)` returns the live `AppBase` instance for a RUNNING app,
or `None` when the app is unknown, not yet started, FAILED, or terminated.

```python
class AlertRouterApp(AppBase[AlertRouterConfig]):
    async def send_alert(self, message: str) -> None:
        # Resolve fresh on every call — never cache across await boundaries
        notifier = self.apps.get("push_notifier")
        if notifier is None:
            self.log.warning("push_notifier is not running; dropping alert")
            return
        await notifier.notify(message)  # type: ignore[union-attr]
```

### Lifetime contract

`get()` always queries the live engine registry. A hot reload replaces the
underlying app instance — a handle obtained before a reload points to the **old,
garbage-collected** instance after the reload completes.

**Resolve per use, never cache:**

```python
# CORRECT — resolve on each call
async def on_event(self) -> None:
    handle = self.apps.get("target_app")
    if handle is not None:
        await handle.do_work()

# WRONG — cached handle goes stale on reload
async def initialize(self) -> None:
    self._target = self.apps.get("target_app")  # stale after target reloads!
```

### Exception propagation

Exceptions raised by the callee propagate to the caller unchanged. The
framework does **not** catch, log, or swallow them on your behalf:

```python
async def call_target(self) -> None:
    target = self.apps.get("risky_app")
    if target is None:
        return
    try:
        await target.risky_method()
    except SomeError as e:
        self.log.error("risky_app.risky_method failed: {e}", e=e)
```

If exception isolation is more important than direct return values, prefer the
local event bus — `listen_app_event` callbacks run through the standard
instrumentation layer and log exceptions without crashing the subscriber.

---

## Choosing Between the Two

| Scenario                                    | Recommended approach          |
| ------------------------------------------- | ----------------------------- |
| Fan-out (one publisher, many consumers)     | Local event bus               |
| HA-optional / no HA                         | Either — both work            |
| Fire-and-forget signal                      | `apps.emit()`                 |
| Need a return value from the target         | `apps.get()` + direct call    |
| Caller should survive callee exceptions     | Local event bus               |
| Caller needs to propagate callee exceptions | `apps.get()` + direct call    |
| Coordination after hot reload               | Local event bus (handle-free) |

---

## API Reference

The API reference entries below summarize available calls.

### `self.apps.emit(event, data=None)`

Publish a local event. `event` must not start with `"domovoy.local:"` (that
prefix is added internally and is reserved). `data` defaults to `{}`.

### `self.callbacks.listen_app_event(event, callback, *, oneshot=False)`

Subscribe to local events. Returns a callback id compatible with
`cancel_callback`. Goes through full callback instrumentation (history, timing,
RUNNING guard).

### `self.apps.get(app_name)`

Return the live `AppBase` instance for `app_name` if it is RUNNING, otherwise
`None`. Resolve per use.
