# State Machine Guide

Built-in FSM helper that standardises transition validation,
entry/exit hooks, timed auto-transitions, and optional ServEnt sensor mirroring.

## Why use StateMachine?

Home automations often contain implicit state machines: a garage door is either
`CLOSED`, `OPENING`, `OPEN`, or `CLOSING`; a heating system cycles through
`IDLE`, `WARMING`, and `RUNNING`. Without a helper these are expressed as bare
instance variables guarded by ad-hoc `if` statements that are easy to corrupt.

`StateMachine` gives you:

- **Declared transitions** — invalid transitions raise immediately.
- **Entry / exit hooks** — register async or sync callbacks that fire on state
  changes in a guaranteed order (exit-old before enter-new).
- **Timed auto-transitions** — arm a `TimerHandle` that fires
  after a configured `Interval`; the timer is cancelled automatically on exit.
- **ServEnt mirroring** — optionally create a Home Assistant sensor that always
  reflects the current state, with no boilerplate.
- **Concurrent safety** — an `asyncio.Lock` serialises concurrent
  `transition_to()` calls; the lock is not held across `await` points inside
  your hooks.
- **Automatic cleanup** — timers are owned by the callbacks plugin and cancelled
  when the app terminates or hot-reloads.

## Quick start

```python
from dataclasses import dataclass
from enum import auto, Enum

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app
from domovoy.applications.types import Interval


class GarageState(Enum):
    CLOSED = auto()
    OPENING = auto()
    OPEN = auto()
    CLOSING = auto()


@dataclass
class GarageConfig(AppConfigBase):
    door_entity: str
    auto_close_after: Interval = Interval(minutes=15)


class GarageApp(AppBase[GarageConfig]):
    async def initialize(self) -> None:
        self.machine = await self.callbacks.state_machine(
            GarageState,
            initial=GarageState.CLOSED,
            transitions={
                GarageState.CLOSED:  [GarageState.OPENING],
                GarageState.OPENING: [GarageState.OPEN, GarageState.CLOSED],
                GarageState.OPEN:    [GarageState.CLOSING],
                GarageState.CLOSING: [GarageState.CLOSED, GarageState.OPEN],
            },
            mirror_to_servent="garage_state",
        )

        # Hooks (async or sync).
        self.machine.on_enter(GarageState.OPEN, self._on_open)
        self.machine.on_exit(GarageState.OPEN, self._on_close_started)

        # Auto-close after the configured interval.
        self.machine.after(
            GarageState.OPEN,
            self.config.auto_close_after,
            goto=GarageState.CLOSING,
        )

        self.callbacks.listen_state(self.config.door_entity, self._on_door_state)

    async def _on_door_state(self, new) -> None:
        match new:
            case "opening":
                await self.machine.transition_to(GarageState.OPENING)
            case "open":
                await self.machine.transition_to(GarageState.OPEN)
            case "closing":
                await self.machine.transition_to(GarageState.CLOSING)
            case "closed":
                await self.machine.transition_to(GarageState.CLOSED)

    async def _on_open(self) -> None:
        self.log.warning("Garage is open — auto-closing in {t}", t=self.config.auto_close_after)

    def _on_close_started(self) -> None:
        self.log.info("Garage closing")


register_app(
    app_class=GarageApp,
    app_name="garage",
    config=GarageConfig(door_entity="cover.garage_door"),
)
```

## API reference

The API reference entries below summarize available calls.

### Creating a state machine

Both access paths below produce identical results:

```python
# Through callbacks (preferred — timers live here):
self.machine = await self.callbacks.state_machine(
    StateEnum,
    initial=StateEnum.IDLE,
    transitions={...},
    mirror_to_servent=None,  # optional
)

# Through utils (convenience alias):
self.machine = await self.utils.state_machine(
    StateEnum,
    initial=StateEnum.IDLE,
    transitions={...},
)
```

**Parameters**

| Parameter           | Type                         | Default  | Description                                                           |
| ------------------- | ---------------------------- | -------- | --------------------------------------------------------------------- |
| `state_type`        | `type[Enum]`                 | required | The enum class whose members are the valid states.                    |
| `initial`           | `TState`                     | required | Starting state. No entry hooks are fired for the initial state.       |
| `transitions`       | `dict[TState, list[TState]]` | required | Allowed transitions. A state absent from the dict is a terminal sink. |
| `mirror_to_servent` | `str \| None`                | `None`   | Servent ID of an auto-created sensor that mirrors the state name.     |

### Registering hooks

```python
# Entry hook (sync or async)
self.machine.on_enter(State.RUNNING, self._started)
self.machine.on_enter(State.RUNNING, some_async_fn)

# Exit hook
self.machine.on_exit(State.RUNNING, self._stopped)
```

Multiple hooks per state are called in registration order. Exit hooks for the
old state run before entry hooks for the new state.

### Timed auto-transitions

```python
# After Interval(minutes=5) in WARMING_UP, auto-transition to RUNNING.
# Accepts Interval, datetime.timedelta, or a parseable string ("5m", "1h30m").
self.machine.after(State.WARMING_UP, Interval(minutes=5), goto=State.RUNNING)
```

The timer is armed on entry to the state and cancelled on exit. If an explicit
`transition_to()` fires first, the timer is cancelled and the auto-transition
never fires.

### Transitioning

```python
# Raises DomovoyStateMachineError on invalid transitions and self-transitions.
await self.machine.transition_to(State.RUNNING)
```

### Inspecting current state

```python
state = self.machine.state    # same as .current
state = self.machine.current
```

## ServEnt mirroring

When `mirror_to_servent="my_state"` is passed, a `sensor.{app_name}_my_state`
entity is created in Home Assistant and its state is updated with the
lower-cased enum member name on every successful transition.

This requires Home Assistant to be configured and the ServEnts custom component
to be installed. When HA is not available, mirroring is silently skipped and
the machine still works normally.

```yaml
# Example sensor value after transition_to(GarageState.OPEN):
# sensor.garage_garage_state: "open"
```

## Error handling

`DomovoyStateMachineError` (from `domovoy.core.errors`) is raised for:

- Transitions not declared in the `transitions` map.
- Self-transitions (a state may not transition to itself).
- Transitions from terminal sinks (states absent from the map).

The machine's state is **never changed** on a failed transition; hooks are not
invoked.

```python
from domovoy.core.errors import DomovoyStateMachineError

try:
    await self.machine.transition_to(State.RUNNING)
except DomovoyStateMachineError as exc:
    self.log.error("Rejected: {e}", e=exc)
```

## Concurrent transition safety

`transition_to()` acquires an internal `asyncio.Lock`. If two coroutines call
it at the same time, the second waits until the first (and all its hooks)
completes. This means hooks can safely `await` without worrying about
concurrent state changes.

## Limitations

- **Re-entry is not supported.** A state cannot transition to itself. Model
  "restart this state" as an explicit `RESETTING` intermediate state, or cancel
  and restart the machine manually.
- **No persistence.** State is in-memory. Use `self.storage.set("state", ...)` in
  your hooks to persist across restarts if needed.
- **Timeout replacement.** Calling `after()` twice for the same state replaces
  the previous configuration. Only the last `after()` per state takes effect.

## Testing

The `StateMachine` class is constructed directly in unit tests. Use the same
fake-clock seam as `TimerHandle` tests to drive timed transitions
deterministically. See `tests/test_state_machine.py` for examples.
