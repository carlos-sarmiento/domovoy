# Entity Creation Example

This runnable dashboard example creates Home Assistant entities from Python
using declarative ServEnt descriptors. It demonstrates:

- a read-only ServEnt sensor
- an editable ServEnt switch
- an editable ServEnt select
- `on_change` callbacks that update another ServEnt

Run it directly:

```bash
domovoy run-app examples/entity_dashboard_apps.py
```

Or copy it into your app path:

```bash
domovoy new-app --from-example entity_dashboard
```

```{literalinclude} ../../../examples/entity_dashboard_apps.py
:language: python
```
