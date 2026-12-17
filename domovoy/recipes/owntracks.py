"""OwnTracks location payload and presence helpers.

This module provides a typed :class:`OwnTracksLocation` dataclass for the
OwnTracks HTTP/MQTT payload format, plus helper functions for common presence
logic (home/away via distance, geofence region events).

OwnTracks documentation: https://owntracks.org/

Typical OwnTracks JSON payload (HTTP or MQTT):

.. code-block:: json

    {
        "_type": "location",
        "lat": 37.7749,
        "lon": -122.4194,
        "acc": 5,
        "batt": 85,
        "tid": "jdoe",
        "tst": 1625097600,
        "conn": "w"
    }

Key fields:

- ``_type``: Message type (e.g. "location", "transition").
- ``lat``, ``lon``: GPS coordinates (decimal degrees).
- ``acc``: Accuracy radius in meters.
- ``batt``: Battery percentage (0-100).
- ``tid``: Device/tracker ID (short identifier).
- ``tst``: Unix timestamp.
- ``conn``: Connection type ("w" for WiFi, "m" for mobile, etc.).

Helper functions for distance calculation and region matching are available
via the recipe app example.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from serde import deserialize

from domovoy.plugins.callbacks.webhook_data import WebhookBody


@deserialize
@dataclass(frozen=True)
class OwnTracksLocation(WebhookBody):
    """Typed OwnTracks location payload.

    This class represents a location update from OwnTracks, suitable for webhook
    or MQTT deserialization. All fields are optional to handle partial payloads,
    but ``lat`` and ``lon`` are required for meaningful presence logic.

    Attributes:
        _type: Message type, typically "location" or "transition".
        lat: Latitude in decimal degrees.
        lon: Longitude in decimal degrees.
        acc: Accuracy (circular error) in meters.
        batt: Battery percentage (0-100).
        tid: Tracker/device ID (short string).
        tst: Unix timestamp (seconds since epoch).
        conn: Connection type ("w"=WiFi, "m"=mobile, "l"=LTE, etc.).
        tag: Optional location tag/region name set by OwnTracks.
        address: Optional reverse-geocoded address.
        altitude: Optional altitude in meters.
        course: Optional heading (0-359 degrees).
        velocity: Optional speed in km/h.
        xtst: Optional "extra timestamp" for transition events (ms since epoch).
        event: Optional event type (e.g. "enter", "leave" for transitions).

    """

    _type: str
    lat: float | None = None
    lon: float | None = None
    acc: int | None = None
    batt: int | None = None
    tid: str | None = None
    tst: int | None = None
    conn: str | None = None
    tag: str | None = None
    address: str | None = None
    altitude: float | None = None
    course: int | None = None
    velocity: int | None = None
    xtst: int | None = None
    event: str | None = None


def distance_meters(
    lat1: float, lon1: float, lat2: float, lon2: float,
) -> float:
    """Calculate distance between two points using the Haversine formula.

    Args:
        lat1: First latitude in decimal degrees.
        lon1: First longitude in decimal degrees.
        lat2: Second latitude in decimal degrees.
        lon2: Second longitude in decimal degrees.

    Returns:
        Distance in meters.

    """
    earth_radius_m = 6371000
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = math.sin(delta_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return earth_radius_m * c


def is_home(
    location: OwnTracksLocation,
    home_lat: float,
    home_lon: float,
    home_radius_meters: float = 500,
) -> bool:
    """Determine if a location is within the home radius.

    Args:
        location: OwnTracksLocation payload.
        home_lat: Home latitude in decimal degrees.
        home_lon: Home longitude in decimal degrees.
        home_radius_meters: Home geofence radius in meters (default 500).

    Returns:
        ``True`` if the location is within the home radius (accounting for GPS
        accuracy), ``False`` otherwise or if coordinates are missing.

    """
    if location.lat is None or location.lon is None:
        return False

    dist = distance_meters(location.lat, location.lon, home_lat, home_lon)
    # Account for GPS accuracy: consider "home" if the center point is within
    # the radius minus the accuracy buffer.
    accuracy_buffer = location.acc or 0
    return dist <= home_radius_meters + accuracy_buffer
