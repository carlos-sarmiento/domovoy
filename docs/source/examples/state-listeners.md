# State Listener Example

This runnable example turns a light on after sustained motion and turns it off
after motion clears. It demonstrates:

- `listen_state(..., to=..., for_=...)` for stable-state holds
- a restartable `TimerHandle`
- Home Assistant service calls through `self.hass.call_service`

Run it directly:

```bash
domovoy run-app examples/motion_light_apps.py
```

Or copy it into your app path:

```bash
domovoy new-app --from-example motion_light
```

```{literalinclude} ../../../examples/motion_light_apps.py
:language: python
```
