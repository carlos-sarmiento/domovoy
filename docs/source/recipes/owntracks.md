# OwnTracks Presence Recipe

Standalone presence detection via OwnTracks, with typed
webhook and MQTT ingestion.

This recipe demonstrates how to integrate OwnTracks location updates into
Domovoy for presence detection, working both with and without Home Assistant.
You can track whether anyone is home based on GPS coordinates, fire automations
on arrival/departure, and expose presence as a binary sensor.

## What is OwnTracks?

[OwnTracks](https://owntracks.org/) is an open-source mobile app that
periodically publishes your device location (GPS, WiFi, or fixed location) to a
server you control. Location updates can arrive via:

- **HTTP POST** (webhook) to a Domovoy endpoint
- **MQTT publish** to a broker (when the MQTT plugin is enabled)

This recipe handles both paths with a single app.

## Quick Start

The quick-start sections below show the shortest setup path.

### 1. Create the Recipe App

Save the following as `apps/owntracks_presence_apps.py` (or copy the pieces
into an existing app) and update the home location in the `register_app` call
at the bottom:

```python
"""OwnTracks presence recipe app."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app
from domovoy.recipes.owntracks import OwnTracksLocation, is_home


@dataclass(kw_only=True)
class OwnTracksPresenceConfig(AppConfigBase):
    """Configuration for OwnTracks presence detection.

    Attributes:
        home_latitude: Latitude of home location (decimal degrees).
        home_longitude: Longitude of home location (decimal degrees).
        home_radius_meters: Radius around home in meters (default 500).
        webhook_enabled: Whether to listen on webhook endpoint (default True).
        mqtt_enabled: Whether to listen on MQTT topic (default False).
        mqtt_device_id: Device ID for MQTT topic filter (e.g. "jdoe").
    """

    home_latitude: float
    home_longitude: float
    home_radius_meters: float = 500
    webhook_enabled: bool = True
    mqtt_enabled: bool = False
    mqtt_device_id: str | None = None


class OwnTracksPresenceApp(AppBase[OwnTracksPresenceConfig]):
    """OwnTracks presence app with webhook and MQTT ingestion."""

    __person_home_sensor: Any
    __currently_home: bool = False

    async def initialize(self) -> None:
        """Set up webhook/MQTT listeners and create home/away binary sensor."""
        # Create binary sensor for presence state
        self.__person_home_sensor = await self.servents.create_binary_sensor(
            "person_home",
            "Person Home",
            device_class="presence",
        )

        # Set initial state to unknown (None)
        await self.__person_home_sensor.set_to(None)

        # Register webhook listener if enabled
        if self.config.webhook_enabled:
            self.callbacks.listen_webhook(
                "location",
                self._on_location_webhook,
                body_type=OwnTracksLocation,
            )
            self.log.info("OwnTracks webhook listener enabled at /apps/{app_name}/location")

        # Register MQTT listener if enabled and configured
        if self.config.mqtt_enabled:
            if not self.config.mqtt_device_id:
                self.log.error("mqtt_enabled=True but mqtt_device_id not configured")
                raise ValueError("mqtt_device_id required when mqtt_enabled=True")

            if not self.mqtt.is_enabled():
                self.log.error("MQTT not configured in config.yml")
                raise RuntimeError("MQTT not enabled")

            mqtt_topic = "owntracks/+/events"
            self.mqtt.listen(
                mqtt_topic,
                self._on_location_mqtt,
                into=OwnTracksLocation,
            )
            self.log.info("OwnTracks MQTT listener enabled on {topic}", topic=mqtt_topic)

    async def _on_location_webhook(self, *, body: OwnTracksLocation) -> None:
        """Handle OwnTracks webhook location update."""
        await self._handle_location_update(body)

    async def _on_location_mqtt(self, *, payload: OwnTracksLocation) -> None:
        """Handle OwnTracks MQTT location update."""
        await self._handle_location_update(payload)

    async def _handle_location_update(self, location: OwnTracksLocation) -> None:
        """Process location update, update sensor state, and fire presence_changed event."""
        if location._type != "location":
            # Ignore non-location messages (e.g. transition, waypoint, etc.)
            self.log.debug("Ignoring non-location message: _type={type}", type=location._type)
            return

        # Determine home/away state
        now_home = is_home(
            location,
            self.config.home_latitude,
            self.config.home_longitude,
            self.config.home_radius_meters,
        )

        # Log location info
        self.log.info(
            "Location update from {tid}: lat={lat}, lon={lon}, acc={acc}m, batt={batt}%, "
            "status={status}",
            tid=location.tid or "unknown",
            lat=location.lat,
            lon=location.lon,
            acc=location.acc,
            batt=location.batt,
            status="HOME" if now_home else "AWAY",
        )

        # Update binary sensor if state changed
        if now_home != self.__currently_home:
            self.__currently_home = now_home
            sensor_state = "on" if now_home else "off"
            await self.__person_home_sensor.set_to(sensor_state)
            self.log.info("Presence changed to {state}", state="HOME" if now_home else "AWAY")

            # Fire internal event for other apps to react to
            await self.apps.emit(
                "presence_changed",
                {
                    "home": now_home,
                    "latitude": location.lat,
                    "longitude": location.lon,
                    "accuracy": location.acc,
                    "device_id": location.tid,
                },
            )


register_app(
    app_class=OwnTracksPresenceApp,
    app_name="owntracks_presence",
    config=OwnTracksPresenceConfig(
        home_latitude=37.7749,        # Your home latitude
        home_longitude=-122.4194,     # Your home longitude
        home_radius_meters=500,       # Home geofence radius in meters
        webhook_enabled=True,         # Enable HTTP webhook ingestion
        mqtt_enabled=False,           # Enable MQTT ingestion (requires MQTT config)
    ),
)
```

### 2. Configure Your Home Location

Update the `register_app` call above with your own coordinates and radius.

### 3. Point OwnTracks at Your Domovoy

In the OwnTracks mobile app, configure HTTP mode:

- **Host**: Your Domovoy server (e.g., `domovoy.example.com`)
- **Port**: 443 (or 8081 if local-only)
- **URL**: `/apps/owntracks_presence/location`
- **Authentication**: HTTP (no auth by default; see signed webhooks below)

Or, for MQTT mode, configure your MQTT broker in `config.yml` and point
OwnTracks to publish to:

```text
owntracks/<device_id>/events
```

(where `<device_id>` is your device name in OwnTracks).

## Features

The feature sections below describe the supported behavior.

### Presence Binary Sensor

The app creates a binary sensor `sensor.owntracks_presence_person_home`
(assuming app name `owntracks_presence`):

- State `on`: Device is within the home radius
- State `off`: Device is outside the home radius
- State `unavailable`: No location update yet, or location is invalid

### Presence Changed Event

On every home→away or away→home transition, the app fires an internal event:

```python
# Event name: "presence_changed"
# Event data:
{
    "home": True,              # True if now home, False if away
    "latitude": 37.7749,
    "longitude": -122.4194,
    "accuracy": 5,             # GPS accuracy in meters
    "device_id": "jdoe",       # OwnTracks device ID
}
```

Other apps can listen to this event:

```python
async def _on_presence_changed(self, *, data: dict[str, Any]) -> None:
    if data["home"]:
        self.log.info("Someone arrived home")
        await self.hass.services.automation.trigger(
            entity_id="automation.welcome_home"
        )
```

### Logging

The app logs all location updates with distance and home/away status:

```text
INFO: Location update from jdoe: lat=37.7749, lon=-122.4194, acc=5m, batt=85%, status=HOME
INFO: Presence changed to AWAY
```

## Webhook Setup

For security, sign your OwnTracks webhook requests with HMAC-SHA256:

### Configure a Webhook Secret

Store your secret in the vault:

```yaml
# config.yml
secrets:
  file: ./secrets.yml
  vault_password_file: ./.vault_pass

# secrets.yml (plaintext before encryption)
owntracks_webhook_secret: "your-shared-secret-here"

# Then encrypt:
# $ domovoy secrets encrypt
```

### Update the App to Verify Signatures

Edit the app's `initialize()` method:

```python
from domovoy.plugins.callbacks.webhook_auth import HmacSha256
from domovoy.applications import SecretRef

async def initialize(self) -> None:
    if self.config.webhook_enabled:
        self.callbacks.listen_webhook(
            "location",
            self._on_location_webhook,
            body_type=OwnTracksLocation,
            auth=HmacSha256(
                secret=SecretRef("owntracks_webhook_secret"),
                header="X-Hub-Signature-256",  # OwnTracks uses this header
                prefix="sha256=",             # OwnTracks prefix format
            ),
        )
```

OwnTracks will compute the HMAC-SHA256 of the request body and include it in the
`X-Hub-Signature-256` header. Domovoy verifies it before invoking your callback.

## MQTT Setup

To ingest OwnTracks updates via MQTT:

### 1. Configure MQTT in `config.yml`

```yaml
mqtt:
  host: mqtt.example.com
  port: 1883
  username: user
  password: !secret mqtt_password
  keepalive: 60
```

### 2. Configure the App

```python
register_app(
    app_class=OwnTracksPresenceApp,
    app_name="owntracks_presence",
    config=OwnTracksPresenceConfig(
        home_latitude=37.7749,
        home_longitude=-122.4194,
        home_radius_meters=500,
        webhook_enabled=False,    # Disable webhook
        mqtt_enabled=True,        # Enable MQTT
        mqtt_device_id="jdoe",    # Match your OwnTracks device ID
    ),
)
```

### 3. Configure OwnTracks for MQTT

In OwnTracks settings:

- **Mode**: MQTT (not HTTP)
- **Broker Host**: Your MQTT broker
- **Broker Port**: 1883 (or 8883 for TLS)
- **Device ID**: `jdoe` (match the config)
- **Publish Topic**: Default (usually empty, resulting in `owntracks/jdoe/events`)

## Understanding Home Detection

The home-detection sections below explain the location logic.

### Distance Calculation

The app uses the [Haversine
formula](https://en.wikipedia.org/wiki/Haversine_formula) to calculate
great-circle distance between your device and home. Distance is in meters.

### Geofence Radius

The `home_radius_meters` parameter (default 500m) defines the home region. Your
device is considered "home" when:

```text
distance_to_home + gps_accuracy <= home_radius
```

This accounts for GPS inaccuracy: if your GPS is off by ±50m and home is 500m
away, you'll still be detected as home until you're clearly beyond the boundary.

### Why Not Region Tags?

OwnTracks also supports region tagging (geofences configured in the app). This
recipe uses distance-based detection instead because:

- **Simpler**: One config value (home location) instead of per-device geofence setup
- **Precise**: GPS distance is reliable to within 5-20m on modern phones
- **Standalone**: Works even if OwnTracks geofence regions aren't synced

For more sophisticated region logic (named zones, battery tracking), extend the
app with additional helpers.

## Home Assistant Integration

The binary sensor created by the app is automatically available in Home
Assistant (if connected):

```yaml
# Home Assistant automations can react to it:
automation:
  - alias: "Welcome Home"
    trigger:
      platform: state
      entity_id: binary_sensor.owntracks_presence_person_home
      to: "on"
    action:
      - service: light.turn_on
        target:
          entity_id: light.hallway
```

## Standalone Mode

This recipe works without Home Assistant:

1. Disable `hass` integration in `config.yml` (or omit it)
2. The binary sensor will not appear in HA, but the presence logic still runs
3. Other apps can still listen to the `presence_changed` event:

```python
async def _on_presence_changed(self, *, data: dict[str, Any]) -> None:
    if data["home"]:
        self.log.info("Home")
        # Trigger standalone automations here
    else:
        self.log.info("Away")
```

## Advanced Customization

The advanced sections below cover deeper customization options.

### Multiple Device Tracking

To track multiple family members, create separate apps:

```python
register_app(
    app_class=OwnTracksPresenceApp,
    app_name="owntracks_alice",
    config=OwnTracksPresenceConfig(
        home_latitude=37.7749,
        home_longitude=-122.4194,
        webhook_enabled=True,
        mqtt_device_id="alice",
    ),
)

register_app(
    app_class=OwnTracksPresenceApp,
    app_name="owntracks_bob",
    config=OwnTracksPresenceConfig(
        home_latitude=37.7749,
        home_longitude=-122.4194,
        webhook_enabled=True,
        mqtt_device_id="bob",
    ),
)
```

Each creates its own binary sensor: `owntracks_alice_person_home`, `owntracks_bob_person_home`.

### Custom Presence Logic

Extend the app to add custom conditions:

```python
async def _handle_location_update(self, location: OwnTracksLocation) -> None:
    now_home = is_home(
        location,
        self.config.home_latitude,
        self.config.home_longitude,
        self.config.home_radius_meters,
    )

    # Also check battery level (e.g., away if < 20%)
    if location.batt is not None and location.batt < 20:
        self.log.warning("Low battery: {batt}%", batt=location.batt)
        # Optionally mark as away or send alert

    # Include accuracy in sensor attributes
    await self.__person_home_sensor.set_attributes({
        "latitude": location.lat,
        "longitude": location.lon,
        "accuracy": location.acc,
        "battery": location.batt,
        "connection": location.conn,
    })
```

## Troubleshooting

The troubleshooting entries below cover common failure modes.

### No Location Updates Received

1. Verify OwnTracks is running and location sharing is enabled
2. Check that your Domovoy endpoint is reachable from your phone
3. Enable debug logging:

   ```yaml
   # config.yml
   logging:
     owntracks_presence:
       level: DEBUG
   ```

4. Test the webhook manually:

   ```bash
   curl -X POST http://localhost:8081/apps/owntracks_presence/location \
     -H "Content-Type: application/json" \
     -d '{"_type":"location","lat":37.7749,"lon":-122.4194,"acc":5}'
   ```

### Binary Sensor Not Appearing in Home Assistant

1. Ensure Home Assistant is connected to Domovoy
2. Check that the app is in RUNNING state:

   ```bash
   domovoy ops check
   ```

3. The sensor entity ID is `binary_sensor.{app_name}_person_home` (e.g., `binary_sensor.owntracks_presence_person_home`)

### HMAC Signature Failures (401 errors)

1. Verify the secret matches in vault and OwnTracks config
2. Ensure the vault secret is unlocked:

   ```bash
   DOMOVOY_VAULT_KEY=<key> domovoy run --config config.yml
   ```

3. Check the header name matches (OwnTracks uses `X-Hub-Signature-256`)

## Reference

The reference sections below collect supporting details.

### OwnTracksLocation Payload Format

```python
from domovoy.recipes.owntracks import OwnTracksLocation

location: OwnTracksLocation
    _type: str           # "location", "waypoint", "transition", etc.
    lat: float | None    # Latitude
    lon: float | None    # Longitude
    acc: int | None      # Accuracy (meters)
    batt: int | None     # Battery (0-100%)
    tid: str | None      # Tracker/device ID
    tst: int | None      # Timestamp (Unix seconds)
    conn: str | None     # Connection type ("w", "m", "l", etc.)
    tag: str | None      # Region tag
    address: str | None  # Reverse-geocoded address
    altitude: float | None
    course: int | None   # Heading (degrees)
    velocity: int | None # Speed (km/h)
    event: str | None    # Event type ("enter", "leave", etc.)
```

### Helper Functions

```python
from domovoy.recipes.owntracks import distance_meters, is_home

# Calculate distance between two points (Haversine formula)
dist = distance_meters(37.7749, -122.4194, 34.0522, -118.2437)  # ~600 km

# Determine if a location is within home radius
home = is_home(
    location,
    home_lat=37.7749,
    home_lon=-122.4194,
    home_radius_meters=500,
)
```

## See Also

- [Webhooks Guide](../guides/webhooks.md) — HMAC signatures and body types
- [MQTT Guide](../guides/mqtt.md) — MQTT plugin
- [ServEnts Guide](../guides/servents.md) — Binary sensors and attributes
- [Secrets Vault](../getting-started/configuration.md#optional-settings) — Managing webhook secrets
- [OwnTracks Documentation](https://owntracks.org/) — OwnTracks features and configuration
