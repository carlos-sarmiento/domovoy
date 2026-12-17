# Advanced Pattern Example

This runnable example models a garage door as a finite state machine and
mirrors the current state into a ServEnt sensor. It demonstrates:

- `self.callbacks.state_machine`
- valid transition maps
- entry hooks
- timed auto-transitions
- `mirror_to_servent`

Run it directly:

```bash
domovoy run-app examples/state_machine_apps.py
```

Or copy it into your app path:

```bash
domovoy new-app --from-example state_machine
```

```{literalinclude} ../../../examples/state_machine_apps.py
:language: python
```
