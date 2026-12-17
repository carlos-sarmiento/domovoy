# Examples

This gallery points at runnable app files under the repository's top-level
`examples/` directory. The docs include those files directly so the snippets
stay in sync with what `domovoy validate --no-config examples/<file>` and the
test suite exercise.

Copy an example into your app directory with:

```bash
domovoy new-app --from-example motion_light
```

Or run one directly while experimenting:

```bash
domovoy run-app examples/motion_light_apps.py
```

## Runnable Gallery

| File                          | What it shows                                             | Run command                                            |
| ----------------------------- | --------------------------------------------------------- | ------------------------------------------------------ |
| `motion_light_apps.py`        | State listeners, `for_`, timer handles, light services    | `domovoy run-app examples/motion_light_apps.py`        |
| `thermostat_schedule_apps.py` | `run_daily(days=...)`, `when=` guards, climate services   | `domovoy run-app examples/thermostat_schedule_apps.py` |
| `webhook_ingester_apps.py`    | Authenticated plain-text webhook into a ServEnt sensor    | `domovoy run-app examples/webhook_ingester_apps.py`    |
| `library_usage_apps.py`       | Registering a ready-made `domovoy.library` app            | `domovoy run-app examples/library_usage_apps.py`       |
| `entity_dashboard_apps.py`    | Declarative ServEnt sensor, switch, select, and callbacks | `domovoy run-app examples/entity_dashboard_apps.py`    |
| `presence_notify_apps.py`     | Presence helpers and actionable HA mobile notifications   | `domovoy run-app examples/presence_notify_apps.py`     |
| `standalone_poller_apps.py`   | HTTP polling, `poll_into`, ServEnt target, notify plugin  | `domovoy run-app examples/standalone_poller_apps.py`   |
| `state_machine_apps.py`       | State machine helper with ServEnt state mirroring         | `domovoy run-app examples/state_machine_apps.py`       |

## Topic Pages

| Page                                      | Runnable source used on the page       |
| ----------------------------------------- | -------------------------------------- |
| [State Listeners](state-listeners.md)     | `examples/motion_light_apps.py`        |
| [Scheduling](scheduling.md)               | `examples/thermostat_schedule_apps.py` |
| [Entity Creation](entity-creation.md)     | `examples/entity_dashboard_apps.py`    |
| [Climate Control](climate-control.md)     | `examples/thermostat_schedule_apps.py` |
| [Webhooks](webhooks.md)                   | `examples/webhook_ingester_apps.py`    |
| [Weather / Polling](weather-openmeteo.md) | `examples/standalone_poller_apps.py`   |
| [Advanced Patterns](advanced.md)          | `examples/state_machine_apps.py`       |
