# Validating Your Config and Apps

`domovoy validate` is a fast, **offline** pre-flight check. It confirms that
your `config.yml` parses and that every app file loads and registers cleanly —
**without** connecting to Home Assistant, binding a port, or starting the
engine. It is designed to run in well under a second, so you can wire it into a
git pre-commit hook or CI step.

## Usage

```bash
# Validate the config in the current directory and its app_path
domovoy validate

# Point at a specific config
domovoy validate -c /path/to/config.yml

# Validate extra files/directories in addition to config's app_path
domovoy validate -c config.yml apps/experimental/

# Validate specific paths only, skipping config parsing
domovoy validate --no-config apps/lighting_apps.py

# Machine-readable output for editors / CI
domovoy validate --json
```

## What it checks

| Check                     | Severity | Detail                                                                    |
| ------------------------- | -------- | ------------------------------------------------------------------------- |
| Config deserialization    | error    | Same line/field-precise diagnostics as `domovoy run` (keys, types, tz).   |
| `app_path` exists         | error    | The directory named by `app_path` must exist.                             |
| App-file syntax / import  | error    | Every `*_apps.py` is imported; syntax and import errors are reported.     |
| Collect-only registration | (info)   | Each `register_app` call is captured without an engine.                   |
| Duplicate app names       | error    | The same `app_name` registered from two files.                            |
| Config dataclass type     | error    | `register_app(config=...)` must receive an `AppConfigBase` instance.      |
| Suffix mismatch           | warning  | A `register_app` call from a file that does not end in `{app_suffix}.py`. |

App files are imported with the **same trust level** as running Domovoy — module
level code executes. Import failures (including code that reaches for Home
Assistant at import time) are reported as findings rather than crashing the
validator.

## Exit codes

- `0` — no error-severity findings (warnings do not fail validation).
- `1` — one or more error findings.

## JSON output

`--json` emits a stable, machine-readable shape:

```json
{
  "ok": false,
  "files_checked": 3,
  "app_names": ["hall_motion", "sunset_light"],
  "findings": [
    {
      "severity": "error",
      "code": "duplicate_app_name",
      "message": "Duplicate app name 'sunset_light': registered in both '.../a_apps.py' and '.../b_apps.py'",
      "path": ".../b_apps.py",
      "app_name": "sunset_light",
      "line": null
    }
  ]
}
```

Finding `code`s are stable identifiers: `config`, `app_path`, `import`,
`duplicate_app_name`, `config_type`, `suffix_mismatch`.

## Pre-commit hook

```yaml
# .pre-commit-config.yaml
repos:
  - repo: local
    hooks:
      - id: domovoy-validate
        name: domovoy validate
        entry: domovoy validate
        language: system
        pass_filenames: false
```

## Collect-only registration (for library authors)

Under the hood, `validate` imports app modules in **collect-only mode**: a
context in which `register_app()` records the registration (app class, name,
config instance) into an in-memory list instead of scheduling real engine
registration. This same mechanism is available programmatically for tooling and
tests:

```python
from domovoy.core.collect import collect_registrations

result = collect_registrations(["apps/"], app_suffix="_apps")
for app in result.apps:
    print(app.app_name, app.app_class.__name__, app.config)
for path, exc in result.import_errors.items():
    print("failed to import", path, exc)
```

`collect_registrations` never touches the engine, an event loop, or Home
Assistant, which makes it the foundation for the public app-testing harness and
dry-run mode.
