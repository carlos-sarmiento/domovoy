# Persistent Storage Guide

The `storage` plugin (`self.storage`) gives apps durable state that survives
engine restarts and hot reloads — no more losing counters and timers every time
a file changes during development. It offers two small surfaces:

- A **key-value store** for app state (`get`/`set`/`delete`/`contains`/`keys`/
  `clear`, plus typed dataclass helpers).
- An **append-only time-series** for personal analytics (`record`/`series`),
  e.g. "how long did the heat pump run each day this winter?".

Both are namespaced per app automatically, so two apps can never collide. The
plugin is always available (no configuration required) and works in standalone
mode with or without Home Assistant.

## How it works

A single SQLite database file is owned by the engine and shared across every
app. All access runs on a dedicated single worker thread, so:

- No database call ever blocks the asyncio event loop.
- Concurrent writes from one app are serialized automatically — no lost writes,
  no corruption, no per-app locking to manage.

The database file location is configurable (see [Configuration](#configuration));
per-app namespacing inside the shared file keeps apps isolated.

## Key-Value Store

Values must be JSON-serializable (`str`, `int`, `float`, `bool`, `None`, `list`,
`dict`, and combinations thereof).

```python
from domovoy.applications import AppBase, EmptyAppConfig


class Counter(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        # Namespaced per app automatically; survives restarts and hot reloads.
        self.run_count = await self.storage.get("run_count", default=0)

    async def on_trigger(self) -> None:
        self.run_count += 1
        await self.storage.set("run_count", self.run_count)
```

`get(key)` returns `None` when the key is missing; pass `default=` to choose a
fallback. The default is only used when the key is truly absent — a stored falsy
value such as `0` or `False` is returned as-is.

Other key-value operations:

```python
await self.storage.set("name", "living_room")
await self.storage.contains("name")   # -> True
await self.storage.keys()             # -> ["name", "run_count"]  (sorted)
await self.storage.delete("name")     # -> True if a value was removed
await self.storage.clear()            # delete every key in this namespace
```

### Typed documents

For richer state, store and load pyserde dataclasses directly:

```python
from dataclasses import dataclass, field
from serde import deserialize, serialize


@deserialize
@serialize
@dataclass
class IrrigationState:
    last_run: str | None = None
    skipped_days: int = 0
    zones: list[str] = field(default_factory=list)


class Irrigation(AppBase[EmptyAppConfig]):
    async def on_skip(self) -> None:
        state = await self.storage.get_typed("state", IrrigationState) or IrrigationState()
        state.skipped_days += 1
        await self.storage.set_typed("state", state)
```

`get_typed(key, cls, default=...)` returns `default` (which itself defaults to
`None`) when the key is absent. A stored value whose shape does not match the
dataclass raises `StorageSerializationError`.

## Time-Series

The series API is an append-only log for personal analytics. There are
deliberately **no dashboards and no retention policies** here — record points and
query ranges, nothing more.

```python
class HeatPump(AppBase[EmptyAppConfig]):
    async def on_power(self, new: float) -> None:
        # timestamp defaults to now; pass timestamp=... to backfill.
        await self.storage.record("heatpump_watts", new)

    async def report(self) -> None:
        from datetime import timedelta

        points = await self.storage.series(
            "heatpump_watts",
            since=self.time.now() - timedelta(days=30),
        )
        for point in points:
            self.log.info("{ts}: {value}", ts=point.timestamp, value=point.value)
```

`series(...)` returns a list of `SeriesPoint` objects (each with a `.timestamp`
and a `.value`) ordered by timestamp ascending. Bound the query with `since=` /
`until=` (inclusive) and cap the number of returned points with `limit=`.

## Sub-Namespaces (multi-instance apps)

When the same app class is registered multiple times (via `register_app` with
different names, or a single instance that manages several zones), use
`scoped(name)` to carve out isolated sub-namespaces:

```python
class ZoneController(AppBase[ZoneConfig]):
    async def initialize(self) -> None:
        zone_storage = self.storage.scoped(self.config.zone_name)
        self.active = await zone_storage.get("active", default=False)
```

Two scopes with different names never collide; two scopes with the same name
intentionally share state. Both key-value and series data respect the scope.

## Failure Handling

- Storing a value that is not JSON-serializable raises
  `StorageSerializationError` (a subclass of `StorageError`). Nothing is
  persisted.
- A `SecretRef` is **refused** by both `set`/`set_typed` and `record` so that
  vault secrets are never written to disk. Resolve `.value` at use-time instead.
- Backend failures (disk full, database error) raise `StorageError` on the
  awaiting call. Storage failures never crash the app or corrupt engine state —
  the exception surfaces exactly where you `await`.

Both exceptions are importable from `domovoy.plugins.storage`:

```python
from domovoy.plugins.storage import StorageError, StorageSerializationError
```

## Configuration

The storage database path is configured in `config.yml`:

```yaml
storage:
  database_path: /var/lib/domovoy/domovoy.db # default
```

There is one database file per deployment. The default follows the runtime-site
convention; point it elsewhere for local development. The parent directory is
created automatically on first use.
