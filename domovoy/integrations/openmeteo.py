"""Open-Meteo weather API data models.

Provides typed dataclasses for Open-Meteo's current weather and forecast endpoints.
Responses are deserialized via pyserde for type safety and validation.

Reference: https://open-meteo.com/en/docs
"""

from __future__ import annotations

from dataclasses import dataclass

from serde import deserialize, serialize


@serialize
@deserialize
@dataclass(frozen=True)
class OpenMeteoCurrentWeather:
    """Typed payload for Open-Meteo's current weather endpoint.

    All fields have sensible defaults to handle sparse API responses. Fields
    are named after Open-Meteo's official API response structure. Wind and
    temperature units depend on the temperature_unit and wind_speed_unit
    request parameters. See weather_code_meaning property for WMO code
    interpretation. Use is_daytime property for convenient daytime check.
    """

    time: str = ""
    interval: int = 3600
    temperature: float = 0.0
    relative_humidity: int = 0
    apparent_temperature: float = 0.0
    precipitation: float = 0.0
    rain: float = 0.0
    showers: float = 0.0
    snowfall: float = 0.0
    weather_code: int = 0
    wind_speed: float = 0.0
    wind_direction: int = 0
    wind_gusts: float = 0.0
    is_day: int = 1
    pressure_msl: float = 0.0
    surface_pressure: float = 0.0
    cloud_cover: int = 0
    visibility: float = 0.0
    cape: float | None = None
    lifted_index: float | None = None

    @property
    def weather_code_meaning(self) -> str:
        """Human-readable description of the WMO weather code.

        WMO code reference:
            0: Clear sky
            1-3: Mainly clear / Partly cloudy / Overcast
            45-48: Foggy / Depositing rime fog
            51-55: Drizzle (Light/Moderate/Dense)
            61-65: Rain (Slight/Moderate/Heavy)
            71-77: Snow (Slight/Moderate/Heavy)
            80-82: Rain showers
            85-86: Snow showers
            95-99: Thunderstorm (with/without hail)
        """
        meanings: dict[int, str] = {
            0: "Clear sky",
            1: "Mainly clear",
            2: "Partly cloudy",
            3: "Overcast",
            45: "Foggy",
            48: "Depositing rime fog",
            51: "Drizzle: Light",
            53: "Drizzle: Moderate",
            55: "Drizzle: Dense",
            61: "Rain: Slight",
            63: "Rain: Moderate",
            65: "Rain: Heavy",
            71: "Snow: Slight",
            73: "Snow: Moderate",
            75: "Snow: Heavy",
            77: "Snow grains",
            80: "Rain showers: Slight",
            81: "Rain showers: Moderate",
            82: "Rain showers: Violent",
            85: "Snow showers: Slight",
            86: "Snow showers: Heavy",
            95: "Thunderstorm",
            96: "Thunderstorm: With slight hail",
            99: "Thunderstorm: With heavy hail",
        }
        return meanings.get(self.weather_code, f"Unknown (code {self.weather_code})")

    @property
    def is_daytime(self) -> bool:
        """Convenience: boolean indicating daytime (is_day == 1)."""
        return self.is_day == 1
