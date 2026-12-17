# Scheduling Example

This runnable thermostat schedule applies weekday setpoints only when an
away-mode helper is off. It demonstrates:

- `run_daily(..., days=[...])`
- `when=` condition guards
- climate service calls

Run it directly:

```bash
domovoy run-app examples/thermostat_schedule_apps.py
```

Or copy it into your app path:

```bash
domovoy new-app --from-example thermostat_schedule
```

```{literalinclude} ../../../examples/thermostat_schedule_apps.py
:language: python
```
