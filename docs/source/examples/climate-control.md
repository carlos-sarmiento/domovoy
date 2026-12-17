# Climate Control Example

This runnable example applies weekday thermostat setpoints with condition
guards. It demonstrates:

- typed climate and input-boolean entity IDs
- daily schedules restricted by weekday
- `when=` guards using `StateIs`
- `climate.set_temperature` service calls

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
