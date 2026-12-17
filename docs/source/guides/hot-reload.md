# Hot Reload Guide

Domovoy automatically reloads apps when their source files change, enabling
rapid development without restarts.

## How Hot Reload Works

1. **File Watcher**: Domovoy monitors your app directory for changes
2. **Dependency Tracking**: Tracks which modules each app imports
3. **Deep Reload**: When a file changes, reloads all affected modules
4. **App Restart**: Terminates and reinitializes affected apps

## Development Workflow

The workflow sections below describe day-to-day development.

### Start Domovoy

```bash
domovoy run --config config.yml
```

### Edit Your Apps

Save changes to any app file, and Domovoy will:

1. Detect the file change
2. Call `finalize()` on affected apps
3. Reload the modified modules
4. Call `initialize()` on restarted apps

### Watch the Logs

```text
INFO: File changed: /apps/lighting_apps.py
INFO: Reloading app: sunset_light
INFO: App sunset_light terminated
INFO: App sunset_light initialized
```

## Making Apps Reload-Safe

The sections below describe reload-safe app patterns.

### Idempotent Initialization

Your `initialize()` method may be called multiple times due to reloads:

```python
async def initialize(self) -> None:
    # Good: Each reload creates fresh listeners
    # Old listeners are automatically cleaned up
    self.callbacks.listen_state(
        self.config.entity_id,
        self.on_change,
    )

    # Good: ServEnts entities are deduplicated by ID
    self.sensor = await self.servents.create_sensor(
        servent_id="my_sensor",  # Same ID = same entity
        name="My Sensor",
    )
```

### Cleanup in finalize()

Use `finalize()` to clean up resources that shouldn't persist:

```python
async def initialize(self) -> None:
    self.session = aiohttp.ClientSession()

async def finalize(self) -> None:
    # Clean up external resources
    if hasattr(self, 'session'):
        await self.session.close()
```

### Avoid Global State

```python
# Bad: Global state persists across reloads
_global_counter = 0

class MyApp(AppBase[MyAppConfig]):
    async def initialize(self) -> None:
        global _global_counter
        _global_counter += 1  # Keeps incrementing on reload!

# Good: Instance state is reset on reload
class MyApp(AppBase[MyAppConfig]):
    async def initialize(self) -> None:
        self.counter = 0  # Fresh on each reload
```

## Dependency Tracking

Domovoy tracks module dependencies automatically:

```text
apps/
├── lighting_apps.py      # App file
├── climate_apps.py       # App file
└── utils/
    └── helpers.py        # Shared module
```

If `helpers.py` changes:

- Apps that import `helpers` will be reloaded
- Apps that don't import it are unaffected

## Reload Triggers

Hot reload triggers when:

- App file (ending with `_apps.py`) is modified
- Any Python module imported by an app is modified
- Configuration changes that require a restart

Hot reload does NOT trigger when:

- Non-Python files change
- Files outside the app directory change
- Config file changes (requires manual restart)

## Reload Feedback (Reload Events)

Every reload cascade — whether triggered by saving a file or requested on demand
— produces a structured **reload event**. This answers the question
"did my last save take, which apps restarted, which failed, and is the house
still running the old code?" without grepping interleaved logs.

### The Reload Summary Line

Each reload emits a single summary line:

```text
INFO: Reload #42 of /apps/lighting_apps.py: 2 app(s) restarted OK (sunset_light, porch), 1 FAILED (pool_pump: ValueError: bad config) in 812ms
```

If a **syntax or import error** aborts the module reload, the apps keep running
their previous code and the summary says so explicitly:

```text
INFO: Reload #43 of /apps/lighting_apps.py ABORTED: SyntaxError: invalid syntax (lighting_apps.py, line 42) — apps still running PREVIOUS code (5ms)
```

This "old code still running" signal is the single most useful piece of reload
feedback: your edit did not take effect, but your automations are not dead.

### What a Reload Event Records

Each event is a JSON-serializable record with:

- `reload_id` — monotonic "Reload #N" counter
- `trigger` — `file_change`, `file_deletion`, or `on_demand`
- `trigger_files` — the file(s) that triggered the cascade
- `modules_reloaded` — the Python modules that were re-imported
- `apps_terminated` / `apps_started` — app names
- `app_outcomes` — per app: status before/after, whether it `regressed`
  (was RUNNING, now FAILED), and the first error line
- `outcome` — `ok`, `partial`, `aborted`, or `noop`
- `old_code_still_running` — `true` on a syntax/import failure
- `first_error_line` and `duration_ms`

### Regression Notifications

When a reload takes an app from RUNNING to FAILED, Domovoy logs a WARNING
identifying the regressed app(s). Dashboards or notification integrations can use
that warning as the alert signal while you are editing over SSH or VS Code
Remote. Disable it with
`reload_history.notify_on_regression: false`.

### Configuration

```yaml
reload_history:
  history_size: 50 # default; recent reload events kept in memory
  error_line_max_chars: 2048 # default; per-record first-error-line cap
  notify_on_regression: true # default; WARN on RUNNING -> FAILED regressions
```

### Inspecting Recent Reloads

Recent reload events are exposed through the web API without reading logs:

- **GraphQL**: `query { recentReloads(limit: 20) { reloadId trigger outcome
  oldCodeStillRunning summary appOutcomes { appName status regressed
  firstErrorLine } } }`
- **MCP**: the `get_recent_reloads` tool (an agent can ask "did my last reload
  take?")

## Reload on Demand

You can force a reload without touching files. Unlike
`restart_app` — which only re-runs `initialize()` on the *existing* code — a
reload also **re-imports the module**, picking up source edits. Both the file
watcher and the on-demand path route through the exact same reload cascade, so
the behavior and the resulting reload event are identical.

- **GraphQL mutations** (enabled whenever the dependency tracker is running):

  ```graphql
  mutation { reloadApp(appName: "sunset_light") { success message event { reloadId outcome } } }
  mutation { reloadFile(path: "/apps/lighting_apps.py") { success message } }
  ```

- **MCP tool** `reload(target)` — `target` is an app name or a file path under
  the apps directory.

Future surfaces build on this same entrypoint: the dashboard Reload button
 and the `domovoy reload` CLI command.

## Debugging Reloads

The subsections below expand on this topic.

### Check App Status

Use the meta plugin to check current status:

```python
status = self.meta.get_status()
self.log.info("App status: {status}", status=status)
```

### Manual Restart

Create a reload button for manual restarts:

```python
async def initialize(self) -> None:
    await self.servents.enable_reload_button()
```

Or programmatically:

```python
await self.meta.restart_app()
```

### Logging on Lifecycle Events

```python
async def initialize(self) -> None:
    self.log.info("App initializing...")
    # Setup code
    self.log.info("App initialized successfully")

async def finalize(self) -> None:
    self.log.info("App finalizing...")
    # Cleanup code
    self.log.info("App finalized")
```

## Common Issues

The subsections below expand on this topic.

### State Lost on Reload

Use ServEnts to persist state in Home Assistant:

```python
async def initialize(self) -> None:
    self.counter_sensor = await self.servents.create_sensor(
        servent_id="counter",
        name="Counter",
        default_state=0,
    )

    # State persists in HA across reloads
    current = self.counter_sensor.get_state()
```

### Callbacks Not Firing After Reload

Callbacks are automatically cleaned up and recreated. If callbacks aren't
firing:

1. Check for errors in `initialize()`
2. Verify entity IDs are correct
3. Check Home Assistant connection

### Module Import Errors

If a syntax error prevents loading:

```text
ERROR: Failed to reload module: my_apps
ERROR: SyntaxError on line 42
```

Fix the error and save - Domovoy will retry automatically.

## Best Practices

The recommendations below summarize reliable usage patterns.

### Keep Apps Small

Smaller apps reload faster and are easier to debug:

```python
# Good: One responsibility per app
class LightController(AppBase[LightConfig]):
    ...

class MotionHandler(AppBase[MotionConfig]):
    ...

# Avoid: One giant app doing everything
class EverythingApp(AppBase[HugeConfig]):
    ...
```

### Use Typed Configuration

Catch errors at reload time:

```python
@dataclass
class MyAppConfig(AppConfigBase):
    entity_id: EntityID  # Type checked
    threshold: float     # Type checked
```

### Test Incrementally

1. Make a small change
2. Save and watch logs
3. Verify behavior
4. Repeat

## Production Considerations

In production:

- Hot reload continues to work
- Reload events are recorded automatically (see
  [Reload Feedback](#reload-feedback-reload-events)); watch `recentReloads`
  or the reload summary line
- Monitor for reload loops (continuous errors) and RUNNING -> FAILED regressions
- Use `finalize()` to ensure clean shutdown

```python
async def finalize(self) -> None:
    self.log.info("App shutting down - cleaning up resources")
    # Ensure all cleanup happens
```
