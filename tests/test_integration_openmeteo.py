"""Tests for Open-Meteo weather integration.

Covers:
- OpenMeteoCurrentWeather typed payload parsing from real Open-Meteo JSON.
- Weather code interpretation.
- Daytime convenience property.
- Handling of optional/sparse fields.
"""

from __future__ import annotations

import json

import pytest
from serde.json import from_json

from domovoy.integrations.openmeteo import OpenMeteoCurrentWeather


# Real Open-Meteo current-weather response sample (minimal fields)
OPENMETEO_MINIMAL_JSON = """{
    "time": "2025-07-03T14:30:00",
    "interval": 3600,
    "temperature": 24.5,
    "relative_humidity": 65,
    "apparent_temperature": 25.1,
    "precipitation": 0.0,
    "rain": 0.0,
    "showers": 0.0,
    "snowfall": 0.0,
    "weather_code": 2,
    "wind_speed": 12.3,
    "wind_direction": 225,
    "wind_gusts": 18.5,
    "is_day": 1,
    "pressure_msl": 1013.25,
    "surface_pressure": 1015.0,
    "cloud_cover": 20,
    "visibility": 10000.0
}"""

# More complete sample with optional fields
OPENMETEO_COMPLETE_JSON = """{
    "time": "2025-01-15T10:00:00",
    "interval": 3600,
    "temperature": -2.5,
    "relative_humidity": 85,
    "apparent_temperature": -8.2,
    "precipitation": 2.1,
    "rain": 0.0,
    "showers": 2.1,
    "snowfall": 0.0,
    "weather_code": 81,
    "wind_speed": 22.1,
    "wind_direction": 270,
    "wind_gusts": 35.8,
    "is_day": 0,
    "pressure_msl": 1005.5,
    "surface_pressure": 1008.0,
    "cloud_cover": 95,
    "visibility": 5000.0,
    "cape": 45.2,
    "lifted_index": -3.5
}"""

# Thunderstorm sample
OPENMETEO_STORM_JSON = """{
    "time": "2025-06-15T18:45:00",
    "interval": 3600,
    "temperature": 28.9,
    "relative_humidity": 75,
    "apparent_temperature": 32.1,
    "precipitation": 8.5,
    "rain": 8.5,
    "showers": 0.0,
    "snowfall": 0.0,
    "weather_code": 96,
    "wind_speed": 34.2,
    "wind_direction": 180,
    "wind_gusts": 52.3,
    "is_day": 1,
    "pressure_msl": 999.8,
    "surface_pressure": 1002.5,
    "cloud_cover": 100,
    "visibility": 2000.0,
    "cape": 2100.5,
    "lifted_index": 1.2
}"""


class TestOpenMeteoCurrentWeatherParsing:
    """Test deserialization of Open-Meteo responses."""

    def test_minimal_payload(self) -> None:
        """Parse minimal well-formed response."""
        payload = from_json(OpenMeteoCurrentWeather, OPENMETEO_MINIMAL_JSON)
        assert payload.temperature == 24.5
        assert payload.relative_humidity == 65
        assert payload.weather_code == 2
        assert payload.wind_direction == 225
        assert payload.is_daytime is True
        assert payload.cape is None
        assert payload.lifted_index is None

    def test_complete_payload(self) -> None:
        """Parse complete response with optional fields."""
        payload = from_json(OpenMeteoCurrentWeather, OPENMETEO_COMPLETE_JSON)
        assert payload.temperature == -2.5
        assert payload.apparent_temperature == -8.2
        assert payload.weather_code == 81
        assert payload.is_daytime is False
        assert payload.cape == 45.2
        assert payload.lifted_index == -3.5
        assert payload.showers == 2.1
        assert payload.rain == 0.0

    def test_weather_code_interpretation(self) -> None:
        """Test weather_code_meaning property."""
        minimal = from_json(OpenMeteoCurrentWeather, OPENMETEO_MINIMAL_JSON)
        assert "Partly cloudy" in minimal.weather_code_meaning

        complete = from_json(OpenMeteoCurrentWeather, OPENMETEO_COMPLETE_JSON)
        assert "Moderate" in complete.weather_code_meaning

        storm = from_json(OpenMeteoCurrentWeather, OPENMETEO_STORM_JSON)
        assert "hail" in storm.weather_code_meaning.lower()

    def test_weather_code_unknown(self) -> None:
        """Test unknown weather code gracefully."""
        data = json.loads(OPENMETEO_MINIMAL_JSON)
        data["weather_code"] = 999
        payload = from_json(OpenMeteoCurrentWeather, json.dumps(data))
        assert "Unknown" in payload.weather_code_meaning

    def test_daytime_property(self) -> None:
        """Test is_daytime convenience property."""
        minimal = from_json(OpenMeteoCurrentWeather, OPENMETEO_MINIMAL_JSON)
        assert minimal.is_daytime is True

        complete = from_json(OpenMeteoCurrentWeather, OPENMETEO_COMPLETE_JSON)
        assert complete.is_daytime is False

        # Edge case: night
        data = json.loads(OPENMETEO_MINIMAL_JSON)
        data["is_day"] = 0
        payload = from_json(OpenMeteoCurrentWeather, json.dumps(data))
        assert payload.is_daytime is False

    def test_frozen_dataclass(self) -> None:
        """Verify dataclass is immutable."""
        payload = from_json(OpenMeteoCurrentWeather, OPENMETEO_MINIMAL_JSON)
        with pytest.raises(Exception):  # noqa: B017, PT011 - dataclasses.FrozenInstanceError
            payload.temperature = 99.9  # type: ignore[misc]

    def test_serialization_roundtrip(self) -> None:
        """Verify serialize/deserialize roundtrip."""
        original = from_json(OpenMeteoCurrentWeather, OPENMETEO_COMPLETE_JSON)
        # Serialize and deserialize
        from serde.json import to_json

        json_str = to_json(original)
        restored = from_json(OpenMeteoCurrentWeather, json_str)
        assert restored.temperature == original.temperature
        assert restored.weather_code == original.weather_code
        assert restored.cape == original.cape


class TestOpenMeteoWeatherCodeMeanings:
    """Validate weather code interpretation table coverage."""

    def test_clear_sky(self) -> None:
        """Code 0: clear."""
        data = json.loads(OPENMETEO_MINIMAL_JSON)
        data["weather_code"] = 0
        payload = from_json(OpenMeteoCurrentWeather, json.dumps(data))
        assert "Clear" in payload.weather_code_meaning

    def test_drizzle_codes(self) -> None:
        """Codes 51-55: drizzle variants."""
        for code, expected_word in [(51, "Light"), (53, "Moderate"), (55, "Dense")]:
            data = json.loads(OPENMETEO_MINIMAL_JSON)
            data["weather_code"] = code
            payload = from_json(OpenMeteoCurrentWeather, json.dumps(data))
            assert expected_word in payload.weather_code_meaning

    def test_rain_codes(self) -> None:
        """Codes 61-65: rain variants."""
        for code, expected_word in [(61, "Slight"), (63, "Moderate"), (65, "Heavy")]:
            data = json.loads(OPENMETEO_MINIMAL_JSON)
            data["weather_code"] = code
            payload = from_json(OpenMeteoCurrentWeather, json.dumps(data))
            assert expected_word in payload.weather_code_meaning

    def test_snow_codes(self) -> None:
        """Codes 71-77: snow variants."""
        for code in [71, 73, 75, 77]:
            data = json.loads(OPENMETEO_MINIMAL_JSON)
            data["weather_code"] = code
            payload = from_json(OpenMeteoCurrentWeather, json.dumps(data))
            assert "Snow" in payload.weather_code_meaning

    def test_fog_codes(self) -> None:
        """Codes 45, 48: fog or rime fog."""
        for code in [45, 48]:
            data = json.loads(OPENMETEO_MINIMAL_JSON)
            data["weather_code"] = code
            payload = from_json(OpenMeteoCurrentWeather, json.dumps(data))
            assert "fog" in payload.weather_code_meaning.lower()

    def test_thunderstorm_codes(self) -> None:
        """Codes 95-99: thunderstorm."""
        for code in [95, 96, 99]:
            data = json.loads(OPENMETEO_MINIMAL_JSON)
            data["weather_code"] = code
            payload = from_json(OpenMeteoCurrentWeather, json.dumps(data))
            assert "Thunderstorm" in payload.weather_code_meaning
