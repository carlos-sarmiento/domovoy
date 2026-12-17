"""Home Assistant core configuration access.

Exposes the Home Assistant instance's core config: location (latitude, longitude,
elevation), unit system, time zone, version, and other global settings. The config
is cached in :class:`~domovoy.plugins.hass.core.HassCore`, primed on connect,
refreshed via the ``core_config_updated`` event, and re-fetched after a reconnect.

This module contains only the typed data model. The caching and refresh logic
lives in ``HassCore``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class HaCoreConfig:
    """Home Assistant instance core configuration.

    Attributes:
        latitude: The latitude of the home's location (degrees, typically -90 to 90).
        longitude: The longitude of the home's location (degrees, typically -180 to 180).
        elevation: The elevation of the home in meters above sea level.
        unit_system: The unit system for the instance ("metric" or "us_customary").
        time_zone: The configured time zone (e.g., "America/New_York").
        version: The Home Assistant version string (e.g., "2025.1.0").
        location_name: The human-friendly name of the home's location (e.g., "Home").
        currency: The preferred currency code (e.g., "USD").
        country: The country code (ISO 3166-1 alpha-2, e.g., "US").
        language: The system language (e.g., "en").
        raw: The complete raw HA response for extension purposes.

    """

    latitude: float
    longitude: float
    elevation: int
    unit_system: str
    time_zone: str
    version: str
    location_name: str | None = None
    currency: str | None = None
    country: str | None = None
    language: str | None = None
    raw: dict[str, Any] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HaCoreConfig:
        """Parse HA's ``get_config`` response into a typed HaCoreConfig.

        HA serializes ``unit_system`` either as a plain string or as a dict of
        per-quantity units (modern HA). Both forms are normalized to a string.

        Args:
            data: The raw response from HA's get_config WebSocket command.

        Returns:
            A typed HaCoreConfig instance.

        """
        unit_system = data.get("unit_system", "metric")
        if isinstance(unit_system, dict):
            # Modern HA returns {"length": "km", "mass": "g", ...}; derive the
            # canonical name from the length unit.
            unit_system = "us_customary" if unit_system.get("length") == "mi" else "metric"

        return cls(
            latitude=data.get("latitude", 0.0),
            longitude=data.get("longitude", 0.0),
            elevation=data.get("elevation", 0),
            unit_system=unit_system,
            time_zone=data.get("time_zone", "UTC"),
            version=data.get("version", "unknown"),
            location_name=data.get("location_name"),
            currency=data.get("currency"),
            country=data.get("country"),
            language=data.get("language"),
            raw=data,
        )
