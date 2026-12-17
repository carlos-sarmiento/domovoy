---
argument-hint: MIXIN_NAME
description:
  Create reusable mixins for domovoy apps. Mixins add shared behavior (storage,
  HTTP clients, rate limiting, etc.) across multiple apps using Python's MRO and
  cooperative inheritance.
metadata:
  author: Carlos
  version: "1.0.0"
  when:
    "When user wants to create a mixin, add shared behavior across apps, or
    extract common logic into a reusable class"
  examples:
    - "Create a mixin for persistent storage"
    - "Add a reusable HTTP client mixin"
    - "Extract this common logic into a mixin"
    - "Write a mixin that adds rate limiting"
  keywords:
    - domovoy
    - mixin
    - reusable
    - shared
    - inheritance
name: domovoy-add-mixin
---

# Skill: Create Domovoy Mixin

Use this skill to create reusable Domovoy mixins.

## When to Use

Use this skill when the user wants to create reusable behavior that can be
shared across multiple domovoy apps. Mixins use Python's cooperative multiple
inheritance (MRO) to hook into the app lifecycle.

## How Mixins Work in Domovoy

Domovoy has no built-in mixin base class. Mixins are plain Python classes that
participate in the Method Resolution Order (MRO) with `AppBase`. They work by:

1. Defining `initialize()` and/or `finalize()` methods that call `super()`
2. Being listed **before** `AppBase` in the class inheritance
3. Using cooperative `super()` calls to chain lifecycle hooks

```text
MRO: MyApp → MyMixin → AppBase → object
                ↓
    MyApp.initialize() calls super().initialize()
        → MyMixin.initialize() calls super().initialize()
            → AppBase.initialize()
```

## Templates

The templates below provide reusable starting points.

### Basic Mixin

A minimal mixin that hooks into the app lifecycle:

```python
from domovoy.applications import AppBase


class HealthCheckMixin:
    """Adds a periodic health check to any app."""

    # Type hint for IDE support - tells the type checker this will be
    # mixed with AppBase, giving access to self.callbacks, self.log, etc.
    self: AppBase

    async def initialize(self) -> None:
        await super().initialize()  # MUST call super - chains to AppBase
        self.callbacks.run_every(
            Interval(minutes=5),
            self._health_check,
        )
        self.log.info("Health check mixin initialized")

    async def _health_check(self) -> None:
        self.log.debug("Health check OK")

    async def finalize(self) -> None:
        self.log.info("Health check mixin finalizing")
        await super().finalize()  # MUST call super
```

**Usage in an app:**

```python
from domovoy.applications import AppBase, EmptyAppConfig

from .mixins.health_check import HealthCheckMixin


class MyApp(HealthCheckMixin, AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        await super().initialize()  # Chains through HealthCheckMixin → AppBase
        self.log.info("MyApp initialized")

    async def finalize(self) -> None:
        await super().finalize()
```

### Mixin with Instance State

Mixins can maintain their own state on `self`:

```python
from domovoy.applications import AppBase


class CounterMixin:
    """Tracks how many times callbacks have fired."""

    self: AppBase

    async def initialize(self) -> None:
        await super().initialize()
        self._counter_mixin_count: int = 0

    def increment_counter(self) -> int:
        self._counter_mixin_count += 1
        return self._counter_mixin_count

    def get_count(self) -> int:
        return self._counter_mixin_count

    async def finalize(self) -> None:
        self.log.info("Total callback count", count=self._counter_mixin_count)
        await super().finalize()
```

### Mixin with Async Resource Management

For mixins that manage resources (HTTP sessions, database connections, file
handles):

```python
import aiohttp

from domovoy.applications import AppBase


class HttpClientMixin:
    """Provides a shared aiohttp session to any app."""

    self: AppBase

    async def initialize(self) -> None:
        await super().initialize()
        self._http_session = aiohttp.ClientSession()
        self.log.debug("HTTP session created")

    @property
    def http(self) -> aiohttp.ClientSession:
        return self._http_session

    async def finalize(self) -> None:
        await self._http_session.close()
        self.log.debug("HTTP session closed")
        await super().finalize()
```

**Usage:**

```python
class ApiPoller(HttpClientMixin, AppBase[ApiPollerConfig]):
    async def initialize(self) -> None:
        await super().initialize()
        self.callbacks.run_every(Interval(minutes=1), self._poll)

    async def _poll(self) -> None:
        async with self.http.get("https://api.example.com/status") as resp:
            data = await resp.json()
            self.log.info("API status", status=data)

    async def finalize(self) -> None:
        await super().finalize()  # HttpClientMixin closes the session
```

### Composing Multiple Mixins

Apps can use multiple mixins. List them left-to-right in order of
initialization:

```python
class MyApp(
    HttpClientMixin,     # initialized first (after super chain resolves)
    HealthCheckMixin,    # initialized second
    AppBase[MyConfig],   # initialized last (base)
):
    async def initialize(self) -> None:
        await super().initialize()  # Chains through all mixins
        # All mixins are now initialized
```

**MRO for this example:**

```text
MyApp → HttpClientMixin → HealthCheckMixin → AppBase → object
```

Each `super().initialize()` call walks this chain left-to-right, so
`AppBase.initialize()` runs first (deepest), then `HealthCheckMixin`, then
`HttpClientMixin`, then `MyApp`.

## Where to Put Mixins

Place mixins in a shared location accessible to all apps:

```text
apps/
├── mixins/
│   ├── __init__.py
│   ├── health_check.py
│   └── http_client.py
├── my_app/
│   ├── my_app.py
│   └── my_app_apps.py
```

## Rules

1. **Always call `await super().initialize()`** - without this, the MRO chain
   breaks and `AppBase.initialize()` never runs
2. **Always call `await super().finalize()`** - same reason, ensures proper
   cleanup
3. **List mixins before `AppBase` in inheritance** - Python MRO requires this
   order
4. **Prefix mixin state with `_`** - e.g., `self._http_session`, to avoid name
   collisions with the app
5. **Use `self: AppBase` type hint** - gives IDE support for `self.log`,
   `self.callbacks`, etc. inside the mixin
6. **Clean up resources in `finalize()`** - anything created in `initialize()`
   should be cleaned up in `finalize()`
7. **Don't assume mixin order** - each mixin should work independently; don't
   depend on another mixin being initialized first
8. **Avoid name collisions** - use descriptive prefixes on mixin attributes
   (e.g., `_counter_mixin_count` not just `_count`)
9. **Keep mixins focused** - one mixin, one responsibility
10. **Don't register callbacks for the app** - mixins should provide utilities,
    not control the app's behavior (unless that's their explicit purpose like
    `HealthCheckMixin`)
