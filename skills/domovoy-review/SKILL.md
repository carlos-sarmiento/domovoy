---
argument-hint: FILE_OR_DIRECTORY
description:
  Review a domovoy app for correctness, best practices, and common pitfalls
  including webhook endpoints and secrets usage. Use when reviewing existing
  apps or before deploying new ones.
metadata:
  author: Carlos
  version: "1.0.0"
  when:
    "When user wants to review a domovoy app, check for issues, or verify best
    practices"
  examples:
    - "Review this domovoy app"
    - "Check my app for issues"
    - "Is this app written correctly"
    - "Audit this domovoy code"
  keywords:
    - domovoy
    - review
    - audit
    - best-practices
    - check
name: domovoy-review
---

# Skill: Review Domovoy App

Use this skill to review Domovoy apps for common issues.

## When to Use

Use this skill to review domovoy apps for correctness, adherence to best
practices, and common pitfalls. Run this before deploying new apps or when
auditing existing ones.

## How to Use

The workflow below describes the standard usage pattern.

### Step 1: Identify Files to Review

If the user specifies a file, review that file. If they specify a directory,
find all `_apps.py` files and their corresponding app modules.

### Step 2: Read All Relevant Files

For each app, read:

- The registration file (`*_apps.py`)
- The app module (imported by the registration file)
- Any mixins or local dependencies

### Step 3: Run Through Checklist

Apply each section of the review checklist below. Report findings organized by
severity:

- **Error**: Will cause the app to fail or malfunction
- **Warning**: Potential issue or deviation from best practice
- **Info**: Suggestion for improvement (optional)

## Review Checklist

The checklist below covers the main review areas.

### A. File Structure

| Check                                               | Severity |
| --------------------------------------------------- | -------- |
| Registration file ends with `_apps.py`              | Error    |
| App class is in a separate module from registration | Warning  |
| Imports are clean (no unused imports)               | Info     |
| No circular imports between modules                 | Error    |

### B. Config Dataclass

| Check                                                    | Severity |
| -------------------------------------------------------- | -------- |
| Uses `@dataclass(kw_only=True)`                          | Error    |
| Inherits from `AppConfigBase` (or uses `EmptyAppConfig`) | Error    |
| Mutable defaults use `field(default_factory=...)`        | Error    |
| `Interval` used for time durations (not raw int/float)   | Warning  |
| Config fields have type annotations                      | Warning  |
| Default values are sensible                              | Info     |

### C. App Class

| Check                                                        | Severity |
| ------------------------------------------------------------ | -------- |
| Inherits from `AppBase[TConfig]` with correct type parameter | Error    |
| `initialize()` is `async def`                                | Error    |
| `finalize()` is `async def` (if present)                     | Error    |
| Mixins listed before `AppBase` in inheritance                | Error    |
| `await super().initialize()` called when using mixins        | Error    |
| No `asyncio.create_task()` - uses callbacks plugin instead   | Warning  |
| No `time.sleep()` - uses `self.time.sleep_for()` instead     | Error    |
| No `print()` - uses `self.log` instead                       | Warning  |
| Callbacks registered in `initialize()`, not constructor      | Warning  |
| Resources cleaned up in `finalize()`                         | Info     |
| `initialize()` is idempotent (safe for hot-reload)           | Warning  |

### D. Registration

| Check                                                 | Severity |
| ----------------------------------------------------- | -------- |
| `register_app()` called at module level               | Error    |
| App name is unique and descriptive (snake_case)       | Warning  |
| Config instance matches the app's type parameter      | Error    |
| `register_app_multiple()` used for multiple instances | Info     |
| `ignore=True` not accidentally set                    | Warning  |

### E. Callbacks

| Check                                                  | Severity |
| ------------------------------------------------------ | -------- |
| All callbacks are bound methods (`self._method`)       | Error    |
| Time strings use `"HH:MM:SS"` format                   | Error    |
| `Interval` values are non-zero                         | Error    |
| `run_at` datetimes are timezone-aware or in the future | Warning  |
| Callback methods are `async def`                       | Info     |
| Callback IDs stored if cancellation is needed later    | Info     |
| Event names are strings, not missing                   | Error    |

### F. Async Correctness

| Check                                                  | Severity |
| ------------------------------------------------------ | -------- |
| All coroutines are awaited                             | Error    |
| No blocking I/O in async context                       | Error    |
| `self.utils.run_in_executor()` used for blocking calls | Warning  |
| No `asyncio.run()` (already inside event loop)         | Error    |
| Proper `asyncio.gather()` for parallel operations      | Info     |

### G. Logging

| Check                                                           | Severity |
| --------------------------------------------------------------- | -------- |
| Uses `self.log` not `logging.getLogger()` or `print()`          | Warning  |
| Structured logging with kwargs: `self.log.info("msg", key=val)` | Info     |
| Appropriate log levels (debug for verbose, info for important)  | Info     |
| No sensitive data in log messages                               | Error    |

### H. Code Quality

| Check                                               | Severity |
| --------------------------------------------------- | -------- |
| Type annotations on method signatures               | Info     |
| No hardcoded magic numbers (use config or Interval) | Warning  |
| Consistent naming conventions (snake_case)          | Info     |
| Error handling in callbacks that do I/O             | Warning  |
| No overly broad `except Exception` without re-raise | Warning  |

### I. Secrets (SecretRef)

| Check                                                              | Severity |
| ------------------------------------------------------------------ | -------- |
| Sensitive values use `SecretRef` (not hardcoded strings)           | Error    |
| `SecretRef` fields reference valid vault keys                      | Warning  |
| `.value` never logged directly (use `.key` or `repr()`)            | Error    |
| `.value` access wrapped in try/except for graceful degradation     | Warning  |
| Config dataclass imports `SecretRef` from `domovoy.applications`   | Error    |
| Registration passes `SecretRef("key_name")` not raw secret strings | Error    |

### J. Webhooks

| Check                                                                   | Severity |
| ----------------------------------------------------------------------- | -------- |
| Body type inherits from `WebhookBody`                                   | Error    |
| Body type has `@deserialize` and `@dataclass` decorators                | Error    |
| `@deserialize` is listed before `@dataclass`                            | Error    |
| Callback return type matches intent (`None` = fire-and-forget, else RR) | Warning  |
| Webhook path is URL-safe (lowercase, hyphens)                           | Warning  |
| HA calls in webhook handlers guarded by `self.hass.is_enabled()`        | Warning  |
| Webhook registered in `initialize()` (not constructor)                  | Warning  |

## Output Format

Present findings as a structured report:

```text
## App Review: {app_name}

### Errors (must fix)
- [E1] {description} at {file}:{line}
- [E2] {description} at {file}:{line}

### Warnings (should fix)
- [W1] {description} at {file}:{line}

### Suggestions (nice to have)
- [S1] {description}

### Summary
{Overall assessment: pass / pass with warnings / needs fixes}
```

## Rules

1. **Read all code before reviewing** - don't make assumptions
2. **Be specific** - reference exact file paths and line numbers
3. **Prioritize by severity** - errors first, then warnings, then suggestions
4. **Don't suggest refactors** unless there's a concrete problem
5. **Check the registration file too** - it's a common source of bugs
6. **Verify imports resolve** - missing deps cause silent failures
7. **Consider hot-reload safety** - apps must survive being restarted
