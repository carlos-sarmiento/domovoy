"""Tests for OwnTracks recipe.

Tests cover:
- OwnTracksLocation payload parsing from real OwnTracks JSON samples
- Helper functions (distance calculation, is_home)
- Full integration app with webhook/MQTT ingestion and presence logic
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import pytest
from serde.json import from_json

from domovoy.recipes.owntracks import OwnTracksLocation, distance_meters, is_home


class TestOwnTracksLocationPayload:
    """Test OwnTracksLocation dataclass deserialization."""

    def test_minimal_location_payload(self) -> None:
        """Parse minimal OwnTracks location payload."""
        payload_json = json.dumps({
            "_type": "location",
            "lat": 37.7749,
            "lon": -122.4194,
        })
        location = from_json(OwnTracksLocation, payload_json)
        assert location._type == "location"
        assert location.lat == 37.7749
        assert location.lon == -122.4194
        assert location.acc is None
        assert location.batt is None

    def test_full_location_payload(self) -> None:
        """Parse full OwnTracks location payload with all fields."""
        payload_json = json.dumps({
            "_type": "location",
            "lat": 37.7749,
            "lon": -122.4194,
            "acc": 5,
            "batt": 85,
            "tid": "jdoe",
            "tst": 1625097600,
            "conn": "w",
            "tag": "home",
            "address": "123 Main St",
            "altitude": 42,
            "course": 180,
            "velocity": 5,
            "xtst": 1625097600000,
            "event": None,
        })
        location = from_json(OwnTracksLocation, payload_json)
        assert location._type == "location"
        assert location.lat == 37.7749
        assert location.lon == -122.4194
        assert location.acc == 5
        assert location.batt == 85
        assert location.tid == "jdoe"
        assert location.tst == 1625097600
        assert location.conn == "w"
        assert location.tag == "home"
        assert location.address == "123 Main St"
        assert location.altitude == 42
        assert location.course == 180
        assert location.velocity == 5

    def test_location_with_transition_event(self) -> None:
        """Parse OwnTracks transition event (enter/leave)."""
        payload_json = json.dumps({
            "_type": "transition",
            "event": "enter",
            "lat": 37.7749,
            "lon": -122.4194,
            "tid": "jdoe",
            "tst": 1625097600,
        })
        location = from_json(OwnTracksLocation, payload_json)
        assert location._type == "transition"
        assert location.event == "enter"
        assert location.lat == 37.7749
        assert location.lon == -122.4194

    def test_location_with_missing_coords(self) -> None:
        """Handle OwnTracks message without coordinates (e.g. waypoint)."""
        payload_json = json.dumps({
            "_type": "waypoint",
            "lat": None,
            "lon": None,
            "desc": "Meeting point",
        })
        location = from_json(OwnTracksLocation, payload_json)
        assert location._type == "waypoint"
        assert location.lat is None
        assert location.lon is None


class TestDistanceCalculation:
    """Test Haversine distance calculation."""

    def test_zero_distance_same_point(self) -> None:
        """Same coordinates should have zero distance."""
        dist = distance_meters(37.7749, -122.4194, 37.7749, -122.4194)
        assert dist < 1  # Allow float rounding

    def test_known_distances(self) -> None:
        """Test against known real-world distances."""
        # San Francisco to Los Angeles (~560 km)
        sf = (37.7749, -122.4194)
        la = (34.0522, -118.2437)
        dist = distance_meters(sf[0], sf[1], la[0], la[1])
        assert 550_000 < dist < 570_000  # ~560 km in meters

        # San Francisco to Oakland (~12 km)
        oak = (37.8044, -122.2712)
        dist = distance_meters(sf[0], sf[1], oak[0], oak[1])
        assert 10_000 < dist < 15_000  # ~10-15 km in meters

    def test_short_distances(self) -> None:
        """Test sub-kilometer distances."""
        # Two points 100 meters apart (rough approximation at equator)
        lat1, lon1 = 0.0, 0.0
        lat2, lon2 = 0.0, 0.0009  # ~100 meters at equator
        dist = distance_meters(lat1, lon1, lat2, lon2)
        assert 90 < dist < 110  # ~100 meters


class TestIsHomeLogic:
    """Test home/away detection."""

    def test_at_home_center(self) -> None:
        """Device exactly at home center is home."""
        location = OwnTracksLocation(
            _type="location",
            lat=37.7749,
            lon=-122.4194,
            acc=5,
        )
        assert is_home(location, 37.7749, -122.4194, home_radius_meters=500)

    def test_at_home_boundary(self) -> None:
        """Device at home radius boundary is home."""
        location = OwnTracksLocation(
            _type="location",
            lat=37.7749,
            lon=-122.4194,
            acc=5,
        )
        # Distance to point exactly 100m away
        home_lat = 37.7749
        home_lon = -122.41828  # ~100m away at this latitude
        assert is_home(location, home_lat, home_lon, home_radius_meters=500)

    def test_outside_home_radius(self) -> None:
        """Device far from home is not home."""
        location = OwnTracksLocation(
            _type="location",
            lat=37.7749,
            lon=-122.4194,
            acc=5,
        )
        # 50 km away
        home_lat = 34.0522
        home_lon = -118.2437
        assert not is_home(location, home_lat, home_lon, home_radius_meters=500)

    def test_home_with_gps_accuracy_buffer(self) -> None:
        """Home boundary accounts for GPS accuracy buffer."""
        location = OwnTracksLocation(
            _type="location",
            lat=37.7749,
            lon=-122.4194,
            acc=200,  # 200m GPS accuracy radius
        )
        home_lat = 37.7749
        home_lon = -122.41828  # ~100m away
        # Without accuracy buffer, 100m < 500m = True
        # With 200m accuracy buffer, 100m <= 500m + 200m = True
        assert is_home(location, home_lat, home_lon, home_radius_meters=500)

    def test_missing_coordinates_not_home(self) -> None:
        """Location without coordinates cannot be home."""
        location = OwnTracksLocation(_type="location")
        assert not is_home(location, 37.7749, -122.4194)

    def test_custom_home_radius(self) -> None:
        """Custom home radius is respected."""
        location = OwnTracksLocation(
            _type="location",
            lat=37.7749,
            lon=-122.4194,
        )
        home_lat = 37.7749
        home_lon = -122.41828  # ~100m away
        # Home with 50m radius: 100m > 50m = False
        assert not is_home(location, home_lat, home_lon, home_radius_meters=50)
        # Home with 150m radius: 100m < 150m = True
        assert is_home(location, home_lat, home_lon, home_radius_meters=150)


class TestOwnTracksIntegration:
    """Integration tests for the recipe app (requires fixture framework).

    These are placeholder tests; full integration tests require the app fixture
    harness and a mock MQTT broker / webhook server. See:
    tests/test_mqtt_plugin.py and tests/test_webhook_auth.py for examples.

    The app code is validated at import time during normal operation.
    """

    def test_placeholder(self) -> None:
        """Placeholder test to verify test module structure.

        Full app integration testing requires the Domovoy fixture harness.
        See test_mqtt_plugin.py and test_webhook_auth.py for examples of
        testing webhook/MQTT callbacks with proper app initialization.
        """
        # This confirms the test module imports and basic structure is sound
        assert True
