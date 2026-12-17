# MQTT (`self.mqtt`)

Subscribe to and publish on an MQTT broker directly from apps —
Zigbee2MQTT, Frigate, Tasmota, OwnTracks, and ESP sensors all speak MQTT, and
with `self.mqtt` Domovoy talks to them **without Home Assistant in the
middle**. The plugin works identically in HA-attached and standalone mode.

The engine owns a single shared broker connection (mirroring how `HassCore`
owns the HA websocket): it reconnects automatically with backoff and replays
every subscription on reconnect. Apps never manage the connection.

## Quick Start

Configure the broker in `config.yml`:

```yaml
mqtt:
  host: 10.0.0.5
```

Subscribe and publish from any app:

```python
class ButtonApp(AppBase[ButtonConfig]):
    async def initialize(self) -> None:
        # Wildcards supported; the callback receives the ACTUAL topic
        self.mqtt.listen("zigbee2mqtt/+/action", self.on_action)

        await self.mqtt.publish("zigbee2mqtt/plug_office/set", {"state": "ON"})

    async def on_action(self, topic: str, payload: str) -> None:
        self.log.info("{topic} -> {payload}", topic=topic, payload=payload)
```

## Configuration

The top-level `mqtt` block is **entirely optional** — without it, Domovoy
never opens a broker connection and any `self.mqtt` call raises
`DomovoyMqttNotEnabledError` (check `self.mqtt.is_enabled()` at runtime, the
same pattern as the hass plugin).

```yaml
mqtt:
  host: 10.0.0.5 # required; broker hostname or IP
  port: 1883 # default
  username: domovoy # optional
  password: { secret: mqtt_password } # optional; plain string also works
  client_id: domovoy # default; MQTT client identifier
  keepalive: 60 # default; seconds
  tls: false # default; true enables TLS
  # tls_ca_cert: /path/to/ca.crt # optional custom CA bundle
  # tls_insecure: false # skip cert verification (testing only)
  reconnect_min_seconds: 1.0 # default; first-retry backoff
  reconnect_max_seconds: 60.0 # default; backoff cap
```

| Key                     | Default     | Description                                          |
| ----------------------- | ----------- | ---------------------------------------------------- |
| `host`                  | (required)  | Broker hostname or IP                                |
| `port`                  | `1883`      | Broker port                                          |
| `username` / `password` | `null`      | Credentials; plain string or `{secret: <vault-key>}` |
| `client_id`             | `"domovoy"` | MQTT client identifier                               |
| `keepalive`             | `60`        | Keepalive interval in seconds                        |
| `tls`                   | `false`     | Enable TLS                                           |
| `tls_ca_cert`           | `null`      | Path to a custom CA bundle                           |
| `tls_insecure`          | `false`     | Disable hostname/cert verification (testing only)    |
| `reconnect_min_seconds` | `1.0`       | Initial reconnect backoff                            |
| `reconnect_max_seconds` | `60.0`      | Reconnect backoff cap (exponential doubling)         |

`username` and `password` accept the `{secret: <vault-key>}` mapping form;
they are resolved from the encrypted vault on every (re)connect, so a vault
hot-reload rotates broker credentials on the next reconnect without a
restart.

## Subscribing

`self.mqtt.listen(topic_filter, callback, *, into=None, qos=0)` registers a
subscription through the normal callback machinery — stats, invocation
history, `domovoy callbacks` / `domovoy explain`, GraphQL, and MCP
`list_callbacks` all show it, and it is cancelled automatically on app
termination and hot reload.

### Callback signatures

Callbacks follow the flexible-signature convention — include only the keyword
parameters you need:

| Parameter       | Type                        | Description                                         |
| --------------- | --------------------------- | --------------------------------------------------- |
| `topic`         | `str`                       | The actual topic (useful with `+` / `#` wildcards)  |
| `payload`       | `str` (or `into=` instance) | Decoded payload — UTF-8 string, or parsed dataclass |
| `payload_bytes` | `bytes`                     | Raw payload bytes (for binary payloads)             |

```python
# Only what you need:
async def on_any(self, topic: str, payload: str) -> None: ...
async def on_binary(self, payload_bytes: bytes) -> None: ...
async def on_signal(self) -> None: ...
def sync_works_too(self, payload: str) -> None: ...
```

### Wildcards

Standard MQTT wildcards are supported and validated at registration time
(an invalid filter raises immediately, failing the app in `initialize()`):

- `+` matches exactly one topic level: `zigbee2mqtt/+/action`
- `#` matches any number of levels (including zero) and must be last:
  `tele/#`

```python
self.mqtt.listen("tele/+/SENSOR", self.on_sensor)   # any device's SENSOR
self.mqtt.listen("frigate/#", self.on_frigate)      # everything under frigate/
```

### Typed payloads (`into=`)

Pass a pyserde `@deserialize` dataclass to parse JSON payloads before
delivery — the same body-model concept as webhooks:

```python
from dataclasses import dataclass
from serde import deserialize

@deserialize
@dataclass
class Z2MButton:
    action: str
    battery: int = 100

class KitchenButton(AppBase[KitchenConfig]):
    async def initialize(self) -> None:
        self.mqtt.listen("zigbee2mqtt/button_kitchen", self.on_button, into=Z2MButton)

    async def on_button(self, payload: Z2MButton) -> None:
        if payload.action == "single":
            ...
```

**Parse failures never crash the app.** A payload that cannot be parsed as
`into=` is logged as a warning (with the topic and a bounded payload snippet
for context) and dropped; the drop is recorded as a `skipped_filtered` entry
in the callback's invocation history, so `get_callback_history` answers "why
didn't it fire?".

### Unsubscribing

`listen()` returns a callback id; cancel it like any other callback:

```python
callback_id = self.mqtt.listen("t/x", self.on_message)
self.callbacks.cancel_callback(callback_id)
```

Termination and hot reload clean up automatically — a reloaded app never
receives duplicate deliveries from its previous incarnation's subscriptions.

## Publishing

`await self.mqtt.publish(topic, payload, *, qos=0, retain=False)` publishes
to a topic (wildcards are rejected — they are subscribe-only). Payload
encoding is automatic:

| Payload type                   | Wire encoding        |
| ------------------------------ | -------------------- |
| `str`, `bytes`, `int`, `float` | As-is                |
| `None`                         | Empty payload        |
| `dict` / `list`                | JSON                 |
| pyserde `@serialize` dataclass | JSON (via `to_json`) |

```python
await self.mqtt.publish("zigbee2mqtt/plug_office/set", {"state": "ON"})
await self.mqtt.publish("cmnd/heater/POWER", b"ON", qos=1)
await self.mqtt.publish("home/announce", "hello", retain=True)
```

### Publishing while disconnected

**Publishes are never buffered.** While the broker connection is down,
`publish()` raises `DomovoyMqttNotConnectedError` immediately so the app can
decide what to do — retry, drop, or wait:

```python
from domovoy.plugins.mqtt import DomovoyMqttNotConnectedError

# Option 1: wait for the connection first (bounded)
if await self.mqtt.wait_for_connection(timeout=30):
    await self.mqtt.publish("cmnd/heater/POWER", "ON")
else:
    self.log.warning("MQTT broker unreachable; skipping command")

# Option 2: catch and handle
try:
    await self.mqtt.publish("cmnd/heater/POWER", "ON")
except DomovoyMqttNotConnectedError:
    self.log.warning("Broker down; command dropped")
```

`self.mqtt.is_connected()` reports the current connection state.

## Reconnect Behavior

The engine reconnects with exponential backoff (`reconnect_min_seconds`
doubling up to `reconnect_max_seconds`, reset on success). On every
reconnect, all active subscriptions are **replayed exactly once** from the
engine-side registry — apps never re-subscribe manually, and a subscription
registered during an outage becomes live as soon as the connection returns.

## Error Semantics

| Situation                          | Behavior                                                              |
| ---------------------------------- | --------------------------------------------------------------------- |
| No `mqtt:` block in config         | `DomovoyMqttNotEnabledError` on any `self.mqtt` call                  |
| Invalid topic filter at `listen()` | `DomovoyMqttError` raised at registration (app FAILED if in init)     |
| Publish while disconnected         | `DomovoyMqttNotConnectedError` (no buffering; see above)              |
| Broker rejects a publish           | `DomovoyMqttError`                                                    |
| Typed payload fails to parse       | Logged + dropped; `skipped_filtered` history entry; app keeps running |
| Exception inside a callback        | Logged by callback instrumentation; app and subscription survive      |

## Dry-Run Mode

Under `domovoy run --dry-run`, `publish()` is logged and
skipped like every other write; subscriptions remain real.

## Key Source Files

- `domovoy/core/services/mqtt/core.py`: `MqttCore` — connection lifecycle,
  reconnect/backoff, subscription registry + replay, wildcard dispatch
- `domovoy/core/services/mqtt/matching.py`: MQTT spec topic matching (`+`/`#`)
- `domovoy/core/services/mqtt/exceptions.py`: `DomovoyMqttError`,
  `DomovoyMqttNotConnectedError`
- `domovoy/plugins/mqtt/__init__.py`: `MqttPlugin` (`self.mqtt`)
- `domovoy/core/configuration.py`: `MqttConfig` (`mqtt:` block)
- `tests/test_mqtt_plugin.py`: matching tables, reconnect/replay, typed
  parse-and-drop, cleanup — all against an in-memory broker double
