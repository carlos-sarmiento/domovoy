# Background Tasks

`self.tasks` gives every app a first-class API for background asyncio tasks that
are automatically cancelled when the app is terminated or hot-reloaded. It also
provides `gather_isolated` — a concurrent gather where one failure logs through
the app's logger and does **not** cancel sibling coroutines.

## Why use `self.tasks` instead of `asyncio.create_task`?

Raw `asyncio.create_task()` creates tasks that are invisible to the framework.
When an app is hot-reloaded (which happens frequently during development), those
tasks keep running against a dead app instance. `self.tasks.create()` registers
each task in an app-scoped registry; the engine cancels them all before calling
`finalize()`, so there is no cross-reload pollution.

`utils.run_async()` has the same problem — it tracks tasks in a global set that
is never torn down per-app. It still exists for backwards compatibility but is
deprecated; prefer `self.tasks.create()` for new code.

## Creating a background task

```python
import asyncio
from domovoy.applications import AppBase, AppConfigBase
from dataclasses import dataclass


@dataclass
class PollerConfig(AppConfigBase):
    poll_interval: int = 30


class PollingApp(AppBase[PollerConfig]):
    async def initialize(self) -> None:
        # The task is owned by this app — auto-cancelled on reload/terminate.
        self.tasks.create(self._poll_loop(), name="poll_loop")

    async def _poll_loop(self) -> None:
        while True:
            await self._do_poll()
            await asyncio.sleep(self.config.poll_interval)

    async def _do_poll(self) -> None:
        self.log.info("Polling…")
        # … do work …
```

The `name=` argument is optional but recommended: it appears in asyncio debug
output and in `task_names()` for introspection.

## The TaskHandle

`create()` returns a `TaskHandle`:

```python
handle = self.tasks.create(self._worker(), name="worker")

# Poll completion without blocking:
if handle.done:
    self.log.info("Worker finished")

# Cancel early if needed:
handle.cancel()

# Inspect the asyncio task name:
self.log.debug("Task name: {n}", n=handle.name)
```

## Automatic cancellation on reload/terminate

The engine calls `tasks_plugin.cancel_all()` as part of every app shutdown,
just before `finalize()` runs. You do not need to cancel tasks manually
unless you want to stop one early.

If you need to clean up resources in `finalize()` that the background task also
touches, the cancellation guarantee means the task is already cancelled (or
done) before `finalize()` is called:

```python
async def finalize(self) -> None:
    # Safe: _poll_loop is already cancelled before finalize() runs.
    await self._flush_buffer()
```

## Inspecting live tasks

```python
names = self.tasks.task_names()
self.log.info("Live background tasks: {names}", names=names)
```

`task_names()` returns only tasks that are still running. Completed tasks are
automatically removed from the registry by their done-callback.

## Isolated gather

`gather_isolated` runs multiple coroutines concurrently and collects both
successes and failures without cancelling siblings:

```python
async def update_all_zones(self) -> None:
    zones = ["kitchen", "bedroom", "living_room"]

    results = await self.tasks.gather_isolated(
        *(self._update_zone(z) for z in zones)
    )

    for zone, result in zip(zones, results):
        if isinstance(result, BaseException):
            self.log.error("Zone {z} update failed: {err}", z=zone, err=result)
        else:
            self.log.info("Zone {z} updated: {r}", z=zone, r=result)
```

The return type is `list[T | BaseException]` — one element per input
coroutine, in the same order. An exception at index *i* does **not** cancel
the coroutine at index *j*. Each failure is also logged automatically through
the app's logger at ERROR level before being placed in the result list.

### Difference from `asyncio.gather`

| Behaviour                    | `asyncio.gather`              | `tasks.gather_isolated` |
| ---------------------------- | ----------------------------- | ----------------------- |
| One failure cancels siblings | Yes (default)                 | No                      |
| Exceptions in result         | With `return_exceptions=True` | Always                  |
| Exception logging            | No                            | Yes, via app logger     |
| Empty input                  | Returns `[]`                  | Returns `[]`            |

## Exception handling

Exceptions in `create()`-owned tasks are caught by the framework's done-callback
and logged at ERROR through the app's logger. They do **not** crash the app or
propagate to the caller (which has already returned from `create()`).

```python
async def _risky_loop(self) -> None:
    while True:
        try:
            await self._fetch()
        except ValueError as e:
            # Handled locally — no framework involvement.
            self.log.warning("Fetch failed: {e}", e=e)
        await asyncio.sleep(10)
```

For truly unexpected exceptions that should be visible in the log, you can let
them propagate to the framework:

```python
async def _worker(self) -> None:
    result = await self._call_external_api()   # if this raises, it's logged
    await self._process(result)
```

## Comparison with `utils.run_async`

| Feature                  | `utils.run_async(fn, *args)` | `self.tasks.create(coro)` |
| ------------------------ | ---------------------------- | ------------------------- |
| Strong reference (no GC) | Yes                          | Yes                       |
| Auto-cancel on reload    | No                           | Yes                       |
| App-scoped logging       | No (global logger)           | Yes                       |
| Returns handle           | Returns `asyncio.Task`       | Returns `TaskHandle`      |
| Status                   | Deprecated                   | Current                   |
