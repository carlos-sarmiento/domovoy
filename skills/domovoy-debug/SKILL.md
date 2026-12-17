---
description:
  Debug and troubleshoot domovoy app issues. Interprets domovoy doctor/validate
  output and guides systematic troubleshooting for lifecycle, callback, hot-reload,
  webhook, and secrets vault issues.
metadata:
  author: Carlos
  version: "2.0.0"
  when:
    "When user has a domovoy app that isn't working, has errors, or behaves
    unexpectedly"
  examples:
    - "My app isn't starting"
    - "Callbacks aren't firing"
    - "Hot reload isn't working"
    - "App keeps restarting"
    - "Debug this domovoy app"
    - "Why is my app in FAILED state"
    - "Webhook returning 404"
    - "SecretRef not resolving"
    - "Secrets not loading"
  keywords:
    - domovoy
    - debug
    - troubleshoot
    - error
    - fix
    - broken
    - webhook
    - secret
    - secretref
    - vault
name: domovoy-debug
---

# Skill: Debug Domovoy App

Use this skill to debug Domovoy app behavior.

## When to Use

Use this skill when a domovoy app has errors, isn't behaving as expected, or the
user needs help diagnosing issues.

**This skill delegates to the `domovoy doctor` and `domovoy validate` CLI
commands** — which automate environment checks, config validation, and file
syntax/import diagnostics. The skill helps interpret the output and guide you
through remaining manual troubleshooting.

## Quick Diagnostic: Run CLI Commands First

Before manual investigation, run these CLI diagnostics to automate common issues:

```bash
# Fast offline validation (syntax, imports, config parse, duplicate app names)
domovoy validate -c config.yml

# Full environment + connectivity checks (adds HA, vault, port, port bindability)
domovoy doctor -c config.yml

# Combined: offline validation + online diagnostics
domovoy check -c config.yml
```

Both `validate` and `doctor` report structured findings with PASS / WARN / FAIL;
exit code is 0 on success. Machine-readable JSON output is available with
`--json` for CI scripts.

**Use the output from these commands to inform your manual debugging.** They will
catch:

- Configuration parse errors and type mismatches
- File syntax/import errors before the engine sees them
- HA connectivity (token, host, WebSocket auth)
- Secrets vault decryptability
- Port bindability
- Duplicate app names
- Missing app files or wrong file suffix

## Debugging Workflow

The workflow below follows the usual debugging sequence.

### Step 1: Run Diagnostics and Gather Context

Run `domovoy validate` and `domovoy doctor` first. Ask the user:

1. What is the app doing (or not doing)?
2. Are there error messages in the logs or in the `doctor` / `validate` output?
3. Did this work before, or is it a new app?
4. Has the app name, file path, or config changed recently?

### Step 2: Read the App Code

Always read:

- The app module (`.py` file with the class)
- The registration file (`_apps.py`)
- Any mixins or dependencies the app uses

### Step 3: Match Against Manual Checklists

If the diagnostics passed but the app still doesn't work, work through the
checklists below systematically to cover runtime issues diagnostics don't catch.

## Common Issues Checklist

The checklist below covers common app failure modes.

### 1. App Not Starting / FAILED State

**Symptom:** App shows status FAILED, or `initialize()` never completes.

**Check:**

- [ ] Does `initialize()` throw an exception? Wrap in try/except temporarily to
      see the error
- [ ] Are all imports valid? Missing dependencies cause import errors
- [ ] If using mixins, is `await super().initialize()` called?
- [ ] Are there circular imports between app modules?
- [ ] Is the app's config valid? Check that all required fields have values

**Common causes:**

```python
# WRONG: Missing super() call with mixin
class MyApp(MyMixin, AppBase[MyConfig]):
    async def initialize(self) -> None:
        self.do_something()  # Mixin not initialized yet!

# RIGHT: Call super first
class MyApp(MyMixin, AppBase[MyConfig]):
    async def initialize(self) -> None:
        await super().initialize()
        self.do_something()
```

### 2. App Not Registering

**Symptom:** App doesn't appear in domovoy at all.

**Check:**

- [ ] Does the registration file end with `_apps.py` (matching the configured
      `app_suffix`)?
- [ ] Is the file in the configured `app_path` directory (or a subdirectory)?
- [ ] Does the file call `register_app()` or `register_app_multiple()` at module
      level?
- [ ] Is there a syntax error preventing the file from loading? Check logs for
      import errors
- [ ] Is `ignore=True` accidentally set in the registration call?
- [ ] Is the app name unique? Duplicate names cause registration rejection

**Common causes:**

```python
# WRONG: File named "my_app_app.py" - doesn't match "_apps.py" suffix
# RIGHT: File named "my_app_apps.py"

# WRONG: Registration inside a function
def setup():
    register_app(...)  # Never called!

# RIGHT: Registration at module level
register_app(...)
```

### 3. Callbacks Not Firing

**Symptom:** Scheduled tasks or event listeners never execute.

**Check:**

- [ ] Is the callback registered in `initialize()`? Callbacks registered
      elsewhere may not survive hot-reload
- [ ] Is the callback method actually on the class (not a local function)?
- [ ] For `run_daily`, is the time format correct? Must be `"HH:MM:SS"` string
- [ ] For `run_every`, is the `Interval` valid (non-zero)?
- [ ] Was the callback ID accidentally cancelled?
- [ ] Is the app in RUNNING state? FAILED apps don't process callbacks
- [ ] For `run_at`, is the datetime in the future? Past datetimes are rejected

**Common causes:**

```python
# WRONG: Callback is a lambda that loses reference
self.callbacks.run_every(Interval(minutes=5), lambda: print("tick"))

# RIGHT: Callback is a bound method
self.callbacks.run_every(Interval(minutes=5), self._tick)

# WRONG: Wrong time format
self.callbacks.run_daily(self._task, "8:00")  # Missing seconds

# RIGHT: Full time string
self.callbacks.run_daily(self._task, "08:00:00")
```

### 4. Hot Reload Not Working

**Symptom:** File changes don't trigger app restart.

**Check:**

- [ ] Is the file inside the configured `app_path`?
- [ ] Is the dependency tracker watching the right directory?
- [ ] Are you editing the correct file? The tracker follows import dependencies
- [ ] Is there a syntax error in the modified file? Check logs for parse errors
- [ ] Is the module being imported correctly? Relative vs absolute import issues

**Note:** Hot reload works by: file change detected → terminate app → reload
modules (deep reload) → re-register and start app. If any step fails, the app
may not restart cleanly.

### 5. Config Issues

**Symptom:** App starts but config values are wrong or missing.

**Check:**

- [ ] Config dataclass uses `@dataclass(kw_only=True)`?
- [ ] Are default values provided for optional fields?
- [ ] For mutable defaults (lists, dicts), is `field(default_factory=...)` used?
- [ ] Are config values passed correctly in `register_app()`?
- [ ] Type mismatches? (e.g., passing `str` where `int` expected)

**Common causes:**

```python
# WRONG: Mutable default
@dataclass(kw_only=True)
class MyConfig(AppConfigBase):
    items: list[str] = []  # Shared between instances!

# RIGHT: Use default_factory
@dataclass(kw_only=True)
class MyConfig(AppConfigBase):
    items: list[str] = field(default_factory=list)
```

### 6. Async/Await Errors

**Symptom:** `RuntimeWarning: coroutine was never awaited` or unexpected
behavior.

**Check:**

- [ ] Are all async methods being awaited?
- [ ] Is the callback properly defined as `async def`?
- [ ] Are you using `asyncio.create_task()` directly? Use callbacks plugin
      instead
- [ ] Are you using `time.sleep()` instead of `self.time.sleep_for()`?

**Common causes:**

```python
# WRONG: Forgot await
async def _check(self) -> None:
    self.time.sleep_for(Interval(seconds=5))  # Returns coroutine, doesn't sleep!

# RIGHT: Await async calls
async def _check(self) -> None:
    await self.time.sleep_for(Interval(seconds=5))

# WRONG: Blocking sleep
import time
async def _check(self) -> None:
    time.sleep(5)  # Blocks the entire event loop!

# RIGHT: Async sleep
async def _check(self) -> None:
    await self.time.sleep_for(Interval(seconds=5))
```

### 7. Logging Not Working

**Symptom:** No log output, or wrong log level.

**Check:**

- [ ] Is the logging config in `config.yml` correct?
- [ ] Is the app using `self.log.info()` (not `print()`)?
- [ ] Is the log level set high enough? `debug` messages won't show with `info`
      level handler
- [ ] Is a custom `logging_config_name` set in `register_app()` but missing from
      `config.yml`?
- [ ] Check `_base` and `_default` log configs in `config.yml`

### 8. Webhook Not Working

**Symptom:** Webhook endpoint returns 404, 400, or never fires the callback.

**Check:**

- [ ] Is the app in RUNNING state? Webhooks return 503 if the app isn't running
- [ ] Is the URL correct? Format:
      `POST http://host:8081/apps/{app_name}/{webhook_path}`
- [ ] Does the body type have both `@deserialize` and `@dataclass` decorators?
- [ ] Is `@deserialize` listed **before** `@dataclass`?
- [ ] Does the body type inherit from `WebhookBody`?
- [ ] Is the request sending `Content-Type: application/json`?
- [ ] Does the JSON body match the dataclass fields? Missing required fields
      cause 400
- [ ] Is the webhook registered in `initialize()`?
- [ ] Check if the callback has the right return type annotation (`None` for
      fire-and-forget, non-`None` for request-response)

**Common causes:**

```python
# WRONG: Missing @deserialize
@dataclass
class MyPayload(WebhookBody):
    action: str  # Deserialization will fail!

# RIGHT: Both decorators in correct order
@deserialize
@dataclass
class MyPayload(WebhookBody):
    action: str

# WRONG: Doesn't inherit WebhookBody
@deserialize
@dataclass
class MyPayload:
    action: str  # Framework won't recognize this!

# RIGHT: Inherits WebhookBody
@deserialize
@dataclass
class MyPayload(WebhookBody):
    action: str
```

**HTTP status codes for debugging:**

| Status | Meaning                             |
| ------ | ----------------------------------- |
| 200    | Request-response callback completed |
| 204    | Fire-and-forget callback accepted   |
| 400    | Bad JSON or deserialization failed  |
| 404    | Webhook path not registered         |
| 500    | Callback raised an exception        |
| 503    | App is not running                  |

### 9. Secrets / SecretRef Not Working

**Symptom:** `SecretsUnavailableError` or `SecretNotFoundError` when accessing
`.value`.

**Check:**

- [ ] Is the `secrets` section configured in `config.yml`?
- [ ] Does the secrets file exist at the configured path?
- [ ] Is the vault password/key available? Check `DOMOVOY_VAULT_KEY` env var,
      `DOMOVOY_VAULT_PASSWORD_FILE`, or `vault_password_file` in config
- [ ] Is the secrets file properly encrypted? Try
      `python domovoy/cli.py secrets decrypt` to verify
- [ ] Does the key exist in the secrets YAML? Key names use dot-notation for
      nested values (e.g., `"database.password"`)
- [ ] Is the `SecretRef` field properly declared in the config dataclass?
- [ ] Is the registration passing `SecretRef("key_name")` (not a raw string)?

**Common causes:**

```python
# WRONG: Passing raw string instead of SecretRef
register_app(
    app_class=MyApp,
    app_name="my_app",
    config=MyConfig(api_key="sk-12345"),  # Not a SecretRef!
)

# RIGHT: Using SecretRef
register_app(
    app_class=MyApp,
    app_name="my_app",
    config=MyConfig(api_key=SecretRef("api_key")),
)

# WRONG: Logging the secret value
self.log.info("Using key: {key}", key=self.config.api_key.value)  # Exposes secret!

# RIGHT: Log the key name only
self.log.info("Using key: {key}", key=self.config.api_key.key)  # Safe: logs "api_key"
```

**Key resolution priority:**

| Priority | Source                          | Description                          |
| -------- | ------------------------------- | ------------------------------------ |
| 1        | `DOMOVOY_VAULT_KEY` env var     | Direct Fernet key (base64)           |
| 2        | `DOMOVOY_VAULT_PASSWORD_FILE`   | Env var pointing to a password file  |
| 3        | `vault_password_file` in config | Config-level path to a password file |

## Debugging Techniques

The techniques below help isolate runtime behavior.

### Add Temporary Logging

```python
async def initialize(self) -> None:
    self.log.debug("initialize() starting")
    # ... setup code ...
    self.log.debug("initialize() complete")

async def _callback(self) -> None:
    self.log.debug("Callback fired", extra_context="value")
```

### Check App Status

```python
async def _debug_status(self) -> None:
    status = self.meta.get_status()
    name = self.meta.get_app_name()
    stats = self.meta.get_app_engine_stats()
    self.log.info("App status", name=name, status=status, stats=stats)
```

### Wrap Initialize in Try/Except

```python
async def initialize(self) -> None:
    try:
        await super().initialize()
        # ... rest of init ...
    except Exception:
        self.log.exception("Failed to initialize")
        raise  # Re-raise to properly mark as FAILED
```

## Rules

1. **Always read the app code first** before suggesting fixes
2. **Check the registration file** - many issues are registration problems
3. **Check logs** - domovoy logs import errors, callback failures, and lifecycle
   events
4. **Don't guess** - use the checklist systematically
5. **Suggest minimal fixes** - don't refactor the app while debugging
6. **Verify the fix works** - check that the app reaches RUNNING state after
   changes
