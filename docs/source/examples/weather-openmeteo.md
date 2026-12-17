# Weather / Polling Example

This runnable example polls Open-Meteo JSON into a ServEnt sensor and sends a
startup message through Domovoy's HA-independent notification plugin. It
demonstrates:

- outbound HTTP polling through `poll_into`
- extracting values from untyped JSON without a third-party model
- `PollErrorPolicy`
- direct notification channels via `self.notify`

Run it directly:

```bash
domovoy run-app examples/standalone_poller_apps.py
```

Or copy it into your app path:

```bash
domovoy new-app --from-example standalone_poller
```

```{literalinclude} ../../../examples/standalone_poller_apps.py
:language: python
```
