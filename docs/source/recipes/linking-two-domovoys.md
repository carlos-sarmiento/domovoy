# Linking Two Domovoys

Exchange events between two Domovoy instances over signed
webhooks and outbound HTTP, composing the existing webhook auth and outbound HTTP primitives.

## Why Not a Federation Layer?

Domovoy intentionally avoids a first-party federation system. Here's why:

- **Distributed systems complexity** — Service discovery, retry queues, partial
  failure semantics, and identity negotiation are heavy. A personal automation
  tool should not own this.
- **Existing primitives suffice** — Signed webhooks + outbound HTTP + optional
  MQTT already compose into exactly what you need.
- **Network simplicity** — Tailscale/WireGuard provides encrypted point-to-point
  links; certificate/identity management is unnecessary.
- **Operational weight** — Monitoring inter-instance health, handling cascading
  failures, and debugging distributed state is work a solo operator should not
  carry.

**Recommendation:** Use this recipe first. A built-in federation layer should
only be reconsidered if these primitives prove insufficient in real deployments.

## Architecture Overview

Two instances, "Sender" and "Receiver", exchange typed events:

1. **Sender App** — Detects an interesting state change (e.g. a water leak),
   creates a `CrossDomovoyEvent` payload, and POSTs it to Receiver's webhook.
2. **Receiver App** — Listens on an authenticated webhook endpoint, verifies the
   HMAC signature, deserializes the typed payload, and either re-emits locally
   or acts directly (fire automations, update entities, etc.).
3. **Failure Mode** — If Receiver is down, Sender catches `HttpRequestError` and
   logs it. You decide the retry strategy (exponential backoff, fire a
   notification, update a sensor, etc.).

The link is **unidirectional** per webhook. For bidirectional sync, create two
apps (one sender, one receiver) on each side.

## Configuration

The configuration examples below show the required settings.

### Receiver Setup (config.yml)

Receiver needs a signed-webhook-capable webapi configuration:

```yaml
webapi:
  port: 8081
  address: 127.0.0.1
  # Optional: global bearer token for other endpoints
  auth_token: "receiver-global-token"
  webhooks:
    enabled: true
    auth_required: true

# Secrets vault for the webhook HMAC key
secrets:
  file: ./secrets.yml
  vault_password_file: ./.vault_pass
```

### Secrets File (Receiver, secrets.yml)

Store the HMAC signing key that both Sender and Receiver will use:

```yaml
# Shared webhook signing key (used by both Sender and Receiver)
cross_domovoy_webhook_key: "your-shared-secret-key-at-least-32-chars"

# Optional: separate key per webhook if you have multiple Senders
# cross_domovoy_webhook_key_sender_a: "..."
# cross_domovoy_webhook_key_sender_b: "..."
```

Encrypt the file:

```bash
python domovoy/cli.py secrets encrypt -c config.yml
```

### Sender Setup (config.yml)

Sender needs outbound HTTP + access to the Receiver's webhook URL:

```yaml
webapi:
  port: 8081
  address: 127.0.0.1
  # Sender doesn't need to listen for cross-Domovoy webhooks (unless bidirectional)

# Secrets vault for the HMAC key and optional Receiver auth
secrets:
  file: ./secrets.yml
  vault_password_file: ./.vault_pass
```

### Secrets File (Sender, secrets.yml)

Store the same HMAC key (and Receiver's bearer token if it uses one):

```yaml
# Same shared webhook signing key as Receiver
cross_domovoy_webhook_key: "your-shared-secret-key-at-least-32-chars"

# Optional: if Receiver enforces global bearer auth on the webhook endpoint
# receiver_webhook_bearer_token: "..."
```

## Event Payload (Inline Dataclass)

Define the event schema inline in your apps. This example is used in both
Receiver and Sender:

```python
from dataclasses import dataclass
from serde import deserialize, serialize
from typing import Any


@serialize
@deserialize
@dataclass
class CrossDomovoyEvent:
    """Event payload for cross-Domovoy communication.

    Attributes:
        event_type: Unique event identifier (e.g. "water_leak_detected").
        timestamp: ISO-8601 timestamp when the event was created.
        source_app: Name of the app that generated the event.
        source_site: Friendly name of the sender's site/house (e.g. "main_house").
        severity: "info", "warning", or "critical".
        data: Arbitrary event-specific data (dict).
    """

    event_type: str
    timestamp: str  # ISO-8601
    source_app: str
    source_site: str
    severity: str  # "info" | "warning" | "critical"
    data: dict[str, Any]
```

## Receiver App Implementation

Save as `apps/cross_domovoy_receiver_apps.py`:

```python
"""Cross-Domovoy event receiver."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from serde import deserialize, serialize

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app
from domovoy.plugins.callbacks.webhook_auth import HmacSha256
from domovoy.applications import SecretRef


# Inline event dataclass (used by both Receiver and Sender)
@serialize
@deserialize
@dataclass
class CrossDomovoyEvent:
    """Event payload for cross-Domovoy communication."""

    event_type: str
    timestamp: str  # ISO-8601
    source_app: str
    source_site: str
    severity: str  # "info" | "warning" | "critical"
    data: dict[str, Any]


@dataclass(kw_only=True)
class CrossDomovoyReceiverConfig(AppConfigBase):
    """Configuration for cross-Domovoy event receiver.

    Attributes:
        webhook_path: Path suffix for the webhook (default: "cross_domovoy_events").
        webhook_secret_key: Name of the secret in vault for HMAC verification.
        create_event_sensor: If True, create a sensor tracking last event type (default: True).
        emit_local_event: If True, fire a "cross_domovoy_event" HA event (when HA is enabled).
        log_critical_only: If True, only log severity="critical" events; others are debug.
    """

    webhook_path: str = "cross_domovoy_events"
    webhook_secret_key: str = "cross_domovoy_webhook_key"
    create_event_sensor: bool = True
    emit_local_event: bool = True
    log_critical_only: bool = True


class CrossDomovoyReceiverApp(AppBase[CrossDomovoyReceiverConfig]):
    """Receiver for cross-Domovoy events via signed webhooks."""

    __last_event_sensor: Any = None

    async def initialize(self) -> None:
        """Set up the webhook listener and optional sensor."""
        # Create optional sensor to track the last received event type
        if self.config.create_event_sensor:
            self.__last_event_sensor = await self.servents.create_sensor(
                "last_cross_domovoy_event",
                "Last Cross-Domovoy Event",
                unit_of_measurement=None,
                state_class=None,
            )

        # Register the webhook with HMAC-SHA256 authentication
        self.callbacks.listen_webhook(
            self.config.webhook_path,
            self._on_event,
            body_type=CrossDomovoyEvent,
            auth=HmacSha256(
                secret=SecretRef(self.config.webhook_secret_key),
                header="X-Domovoy-Signature",
                prefix="sha256=",
            ),
        )

        self.log.info(
            "Cross-Domovoy receiver listening at /apps/{app_name}/{path}",
            path=self.config.webhook_path,
        )

    async def _on_event(self, event: CrossDomovoyEvent) -> None:
        """Handle incoming cross-Domovoy event."""
        level = "error" if event.severity == "critical" else "info"
        if self.config.log_critical_only and event.severity != "critical":
            level = "debug"

        self.log.log(
            level,
            "[{source_site}/{source_app}] {event_type} ({severity}): {data}",
            source_site=event.source_site,
            source_app=event.source_app,
            event_type=event.event_type,
            severity=event.severity,
            data=event.data,
        )

        # Update the sensor if it was created
        if self.__last_event_sensor:
            await self.__last_event_sensor.set_to(event.event_type)

        # Fire a local Home Assistant event for automation use
        if self.config.emit_local_event and self.hass.is_enabled():
            self.hass.fire_event(
                "cross_domovoy_event",
                {
                    "event_type": event.event_type,
                    "source_app": event.source_app,
                    "source_site": event.source_site,
                    "severity": event.severity,
                    "data": event.data,
                    "timestamp": event.timestamp,
                },
            )


register_app(
    app_class=CrossDomovoyReceiverApp,
    app_name="cross_domovoy_receiver",
    config=CrossDomovoyReceiverConfig(),
)
```

## Sender App Implementation

Save as `apps/cross_domovoy_sender_apps.py`:

```python
"""Cross-Domovoy event sender."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from serde import deserialize, serialize

from domovoy.applications import AppBase, AppConfigBase, SecretRef
from domovoy.applications.registration import register_app
from domovoy.applications.types import Interval, Retry
from domovoy.core.services.http import HttpRequestError
import hmac
import hashlib


# Inline event dataclass (same as Receiver)
@serialize
@deserialize
@dataclass
class CrossDomovoyEvent:
    """Event payload for cross-Domovoy communication."""

    event_type: str
    timestamp: str  # ISO-8601
    source_app: str
    source_site: str
    severity: str  # "info" | "warning" | "critical"
    data: dict[str, Any]


@dataclass(kw_only=True)
class CrossDomovoyConfig(AppConfigBase):
    """Configuration for cross-Domovoy sender.

    Attributes:
        receiver_webhook_url: Full URL to the Receiver's webhook
          (e.g. "https://parents-house.local:8081/apps/cross_domovoy_receiver/cross_domovoy_events").
        webhook_secret_key: Name of the secret in vault for HMAC signing.
        source_site: Friendly name of this site (e.g. "main_house").
        receiver_bearer_token: Optional bearer token if Receiver enforces global auth
          (name of secret in vault, or None).
        retry_on_failure: Whether to retry POSTs on connection failure (default: True).
        failure_notification_app: If set, call this app's emit method to notify on failure
          (e.g. "notification_app"). Leave None to skip.
    """

    receiver_webhook_url: str
    webhook_secret_key: str = "cross_domovoy_webhook_key"
    source_site: str = "my_house"
    receiver_bearer_token: str | None = None
    retry_on_failure: bool = True
    failure_notification_app: str | None = None


class CrossDomovoyApp(AppBase[CrossDomovoyConfig]):
    """Sender for cross-Domovoy events."""

    async def initialize(self) -> None:
        """Initialize the sender app."""
        self.log.info(
            "Cross-Domovoy sender initialized; will POST to {url}",
            url=self.config.receiver_webhook_url,
        )

    async def emit(
        self,
        event_type: str,
        severity: str = "info",
        data: dict[str, Any] | None = None,
    ) -> bool:
        """Send a cross-Domovoy event to the Receiver.

        Args:
            event_type: Unique event identifier.
            severity: "info", "warning", or "critical".
            data: Arbitrary event-specific data.

        Returns:
            True if the POST succeeded, False otherwise.
        """
        if data is None:
            data = {}

        event = CrossDomovoyEvent(
            event_type=event_type,
            timestamp=datetime.now(tz=None).isoformat(),
            source_app=self.meta.get_app_name(),
            source_site=self.config.source_site,
            severity=severity,
            data=data,
        )

        try:
            # Get the HTTP body as bytes for HMAC computation
            import json
            body_json = json.dumps(event.to_dict())
            body_bytes = body_json.encode("utf-8")

            # Compute HMAC-SHA256 signature
            secret_value = SecretRef(self.config.webhook_secret_key).value
            signature = hmac.new(
                secret_value.encode("utf-8"),
                body_bytes,
                hashlib.sha256,
            ).hexdigest()

            # Build headers
            headers = {
                "X-Domovoy-Signature": f"sha256={signature}",
            }

            # Add optional bearer token if configured
            if self.config.receiver_bearer_token:
                bearer = SecretRef(self.config.receiver_bearer_token).value
                headers["Authorization"] = f"Bearer {bearer}"

            # POST the event
            await self.http.post_json(
                self.config.receiver_webhook_url,
                body=event,
                headers=headers,
                timeout=Interval(seconds=10),
                retries=Retry(
                    attempts=3 if self.config.retry_on_failure else 1,
                    backoff=Interval(seconds=2),
                    backoff_multiplier=2.0,
                    max_backoff=Interval(seconds=30),
                ),
            )

            self.log.debug(
                "Sent cross-Domovoy event {event_type} to {url}",
                event_type=event_type,
                url=self.config.receiver_webhook_url,
            )
            return True

        except HttpRequestError as e:
            self.log.warning(
                "Cross-Domovoy POST failed: {method} {url} -> {status}",
                method=e.method,
                url=e.url,
                status=e.status or "connection/timeout error",
            )

            # Optionally notify another app of the failure
            if self.config.failure_notification_app:
                try:
                    # The notification app must expose an async method 'notify_failure'
                    # that you've defined in your notification_apps.py
                    pass  # See Failure Handling section
                except Exception as notify_error:
                    self.log.error(
                        "Failed to notify {app} of cross-Domovoy failure: {err}",
                        app=self.config.failure_notification_app,
                        err=str(notify_error),
                    )

            return False

    async def finalize(self) -> None:
        """Cleanup (nothing to do for HTTP)."""
        pass


register_app(
    app_class=CrossDomovoyApp,
    app_name="cross_domovoy_sender",
    config=CrossDomovoyConfig(
        receiver_webhook_url="https://parents-house.local:8081/apps/cross_domovoy_receiver/cross_domovoy_events",
        source_site="main_house",
    ),
)
```

## Usage Example: Water Leak Detection Across Homes

Suppose you have a water leak sensor at your parents' house, and you want your
instance to react.

### Parents' House (Sender)

```python
# apps/water_sensor_apps.py
from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app


class WaterSensorApp(AppBase[AppConfigBase]):
    """Monitor water leak sensor; send alerts to main house."""

    async def initialize(self) -> None:
        # Listen to the water leak binary sensor
        self.callbacks.listen_state(
            "binary_sensor.water_leak",
            self._on_water_leak_change,
        )

    async def _on_water_leak_change(
        self, entity_id: str, new: str, old: str
    ) -> None:
        """Fire on state change."""
        if new == "on":
            # Water detected! Notify main house
            sender_app = self.meta.get_plugin("apps").get("cross_domovoy_sender")
            await sender_app.emit(
                event_type="water_leak_detected",
                severity="critical",
                data={
                    "sensor": "parents_house.water_leak",
                    "location": "basement",
                },
            )
        else:
            # Leak cleared
            sender_app = self.meta.get_plugin("apps").get("cross_domovoy_sender")
            await sender_app.emit(
                event_type="water_leak_cleared",
                severity="info",
                data={"sensor": "parents_house.water_leak"},
            )


register_app(
    app_class=WaterSensorApp,
    app_name="water_sensor",
    config=AppConfigBase(),
)
```

### Main House (Receiver Automation)

The Receiver app already logs and fires Home Assistant events. Add a HA
automation to react:

```yaml
# configuration.yaml
automation:
  - id: cross_domovoy_water_leak_alert
    alias: "Water Leak at Parents' House"
    trigger:
      platform: event
      event_type: cross_domovoy_event
      event_data:
        event_type: water_leak_detected
        severity: critical
    action:
      - service: notify.mobile_app_my_phone
        data:
          title: "Parents' House Alert"
          message: "Water leak detected in basement!"
      - service: light.turn_on
        entity_id: light.hallway
        data:
          brightness: 255
          color_name: red
```

Or, in pure Python within a Domovoy automation app:

```python
class ReactToWaterLeakApp(AppBase[AppConfigBase]):
    async def initialize(self) -> None:
        # Listen to the cross-Domovoy event
        self.callbacks.listen_event(
            "cross_domovoy_event",
            self._on_cross_event,
        )

    async def _on_cross_event(self, event_name: str, data: dict) -> None:
        """React to incoming cross-Domovoy events."""
        if (
            data.get("event_type") == "water_leak_detected"
            and data.get("severity") == "critical"
        ):
            # Send notification
            await self.notify.send(
                title="Parents' House Alert",
                body="Water leak detected in basement!",
                service="ntfy",
            )

            # Flash a light
            await self.hass.services.light.turn_on(
                entity_id="light.hallway",
                brightness=255,
                color_name="red",
            )
```

## Failure Handling

The failure-handling sections below describe recovery behavior.

### Receiver Down: HttpRequestError

When the Receiver is unreachable, `self.http.post_json()` raises `HttpRequestError`:

- **Connection refused** — Receiver port is not listening.
- **Timeout** — Network is down or very slow.
- **Non-2xx response** — Receiver accepted the connection but returned an error
  (e.g. 401 auth failure, 403 vault secret missing).

The Sender app's `emit()` method catches this and logs a warning. You can add
custom logic:

```python
async def emit(self, ...) -> bool:
    try:
        await self.http.post_json(...)
        return True
    except HttpRequestError as e:
        if e.status == 401:
            # Auth failure; likely wrong HMAC key
            self.log.critical("Auth failure: check HMAC key alignment")
        elif e.status == 403:
            # Receiver's vault secret is unavailable
            self.log.error("Receiver vault misconfigured")
        elif e.status is None:
            # Connection/timeout; transient (already retried)
            self.log.warning("Receiver is unreachable")
            # Decide: queue locally, drop, or notify ops
        return False
```

### Retry Policy

The `emit()` method uses exponential backoff by default:

```text
Attempt 1: immediate
Attempt 2: ~2 seconds delay
Attempt 3: ~4 seconds delay
(max delay capped at 30 seconds)
```

Set `retry_on_failure=False` in config to skip retries and fail fast (useful for
stateless fire-and-forget events).

### State Drift

Because the link is HTTP, not consensus-based:

- If Sender POSTs twice but Receiver processes only once (due to a transient
  timeout), the Receiver's state of the external event is correct (it saw only
  one), but Sender's retry counter believes it succeeded (both times).
- If Receiver is down when Sender emits, the Sender will eventually give up and
  log a failure. The event is lost (no queue). Add persistent queuing if that's
  unacceptable (e.g., write to SQLite before POST, delete on success).

## HMAC Signing Details

The `X-Domovoy-Signature` header is computed as:

```text
HMAC-SHA256(secret_key, request_body_bytes)
```

The Receiver verifies the signature before parsing the JSON, so any tampering is
detected immediately. Both Sender and Receiver must agree on the secret key
(stored in the vault and symmetrically accessed).

If you need a different HMAC header name or prefix:

```python
# Receiver
auth=HmacSha256(
    secret=SecretRef("my_secret"),
    header="X-Signature",
    prefix="",  # bare hex digest, no "sha256=" prefix
)

# Sender (adjust signing accordingly)
signature = hmac.new(...).hexdigest()
headers["X-Signature"] = signature  # no prefix
```

## Security Notes

- **Secrets in Vault** — Never hardcode the HMAC key. Use `SecretRef` and the vault.
- **HTTPS in Production** — Always use TLS when posting over the internet.
  Tailscale/WireGuard provides encryption and authentication; add HTTPS on top
  for defense in depth.
- **HMAC Verification** — The Receiver verifies the signature before
  deserialization. If verification fails, a 401 is returned immediately.
- **Vault Hot-Reload** — If you rotate the HMAC key in the vault, the next POST
  uses the new key automatically (no app restart).
- **Rate Limiting** — If the Receiver endpoint is internet-facing, add rate
  limiting to the webhook to prevent brute-force attacks.

## Testing

The testing sections below describe verification steps.

### Local Smoke Test

Run both Sender and Receiver on localhost and fire a test event via the Sender's
`emit()` method:

```bash
# Terminal A: Receiver
domovoy run --config receiver-config.yml

# Terminal B: Sender
domovoy run --config sender-config.yml

# Terminal C: Test (via Python REPL or an app)
# The receiver will log the event and fire a Home Assistant event
```

### Manual Curl Test

```bash
# Compute HMAC
SECRET="your-shared-secret-key-at-least-32-chars"
BODY='{"event_type":"test","timestamp":"2026-07-03T12:00:00","source_app":"manual","source_site":"test","severity":"info","data":{}}'
SIG=$(echo -n "$BODY" | openssl dgst -sha256 -hmac "$SECRET" -hex | sed 's/^.* //')

# POST
curl -X POST http://localhost:8081/apps/cross_domovoy_receiver/cross_domovoy_events \
  -H "Content-Type: application/json" \
  -H "X-Domovoy-Signature: sha256=$SIG" \
  -d "$BODY"
```

## See Also

- [Webhooks Guide](../guides/webhooks.md) — webhook auth, signature verification and body types
- [Outbound HTTP Guide](../guides/http.md) — POST/GET and retry policy
- [MQTT Plugin](../guides/mqtt.md) — MQTT as an alternative transport
- [Notifications Plugin](../guides/notifications.md) — notifications for cross-domain alerts
