# Weather Recipe: Open-Meteo Current Conditions

Fetch current weather from Open-Meteo and expose as Home
Assistant sensor entities, using `poll_into` for scheduled polling and automatic
unavailability on repeated errors.

## Overview

This recipe shows how to:

- Fetch real-time weather data from [Open-Meteo](https://open-meteo.com/) (free, no API key required)
- Parse the response into a typed `OpenMeteoCurrentWeather` dataclass
- Create Home Assistant sensor entities for temperature, humidity, wind speed,
  and more
- Update them every 10 minutes using `poll_into`
- Reuse your home location from either HA's core config or
  Domovoy's `astral` config
- Gracefully mark sensors unavailable after 3 consecutive polling failures
- Works in **standalone mode** (no Home Assistant required) or with HA attached

## Location Configuration

Choose one of two routes:

### Route 1: From Home Assistant Core Config (HA-attached mode)

If Home Assistant is connected, fetch the home location from HA's core config:

```python
if self.hass.is_enabled():
    config = await self.hass.get_ha_config()
    latitude = config.latitude
    longitude = config.longitude
```

### Route 2: From Domovoy's Astral Config (Standalone or HA-optional)

Define location in `config.yml`:

```yaml
astral:
  name: "My Home"
  region: "United States"
  timezone: "America/New_York"
  latitude: 40.7128
  longitude: -74.0060
```

Then access via `get_config()`:

```python
from domovoy.core.configuration import get_main_config

config = get_main_config()
astral = config.get_astral_location()
if astral:
    latitude = astral.latitude
    longitude = astral.longitude
```

## Full Recipe Implementation

```python
from dataclasses import dataclass
from typing import Any

from serde import deserialize

from domovoy.applications import AppBase, AppConfigBase, register_app
from domovoy.integrations.openmeteo import OpenMeteoCurrentWeather
from domovoy.applications.types import Interval
from domovoy.plugins.callbacks.poll_into import PollErrorPolicy


@dataclass(kw_only=True)
class WeatherOpenMeteoConfig(AppConfigBase):
    """Configuration for Open-Meteo weather polling.

    Attributes:
        latitude: Home latitude (degrees).
        longitude: Home longitude (degrees).
        poll_interval: How often to fetch weather (default: 10 minutes).
        unit_system: "metric" for Celsius/km·h, "imperial" for Fahrenheit/mph.
    """

    latitude: float
    longitude: float
    poll_interval: Interval = Interval(minutes=10)
    unit_system: str = "metric"


class WeatherOpenMeteoApp(AppBase[WeatherOpenMeteoConfig]):
    """Standalone weather app using Open-Meteo API.

    Polls Open-Meteo's free weather endpoint every 10 minutes and exposes
    temperature, humidity, wind speed, cloud cover, and weather condition
    as independent Home Assistant sensors.
    """

    async def initialize(self) -> None:
        """Create sensor entities and register polling."""

        # Temperature sensor
        self.temperature = await self.servents.create_sensor(
            "temperature",
            "Temperature",
            icon="mdi:thermometer",
            unit_of_measurement="°C" if self.config.unit_system == "metric" else "°F",
            device_class="temperature",
        )

        # Humidity sensor
        self.humidity = await self.servents.create_sensor(
            "humidity",
            "Humidity",
            icon="mdi:water-percent",
            unit_of_measurement="%",
            device_class="humidity",
        )

        # Wind speed sensor
        self.wind_speed = await self.servents.create_sensor(
            "wind_speed",
            "Wind Speed",
            icon="mdi:wind-power",
            unit_of_measurement="km/h" if self.config.unit_system == "metric" else "mph",
        )

        # Cloud cover sensor
        self.cloud_cover = await self.servents.create_sensor(
            "cloud_cover",
            "Cloud Cover",
            icon="mdi:cloud-percent",
            unit_of_measurement="%",
        )

        # Weather code sensor (numeric)
        self.weather_code = await self.servents.create_sensor(
            "weather_code",
            "Weather Code (WMO)",
            icon="mdi:weather-cloudy",
        )

        # Weather description (text)
        self.weather_description = await self.servents.create_sensor(
            "weather_description",
            "Weather Description",
            icon="mdi:weather-cloudy",
        )

        # Build Open-Meteo URL
        url = (
            f"https://api.open-meteo.com/v1/forecast?"
            f"latitude={self.config.latitude}&"
            f"longitude={self.config.longitude}&"
            f"current=temperature_2m,relative_humidity_2m,apparent_temperature,"
            f"precipitation,rain,showers,snowfall,weather_code,"
            f"wind_speed_10m,wind_direction_10m,wind_gusts_10m,is_day,"
            f"cloud_cover,visibility,pressure_msl,surface_pressure&"
            f"temperature_unit={'celsius' if self.config.unit_system == 'metric' else 'fahrenheit'}&"
            f"wind_speed_unit={'kmh' if self.config.unit_system == 'metric' else 'mph'}&"
            f"timezone=auto"
        )

        # Start polling: fetch every 10 minutes, extract field, update sensor
        self.callbacks.poll_into(
            url=url,
            into=OpenMeteoCurrentWeatherResponse,  # See below
            extract=lambda resp: resp.current.temperature,
            target=self.temperature,
            every=self.config.poll_interval,
            on_error=PollErrorPolicy(mark_unavailable_after=3),
        )

        self.callbacks.poll_into(
            url=url,
            into=OpenMeteoCurrentWeatherResponse,
            extract=lambda resp: resp.current.relative_humidity,
            target=self.humidity,
            every=self.config.poll_interval,
            on_error=PollErrorPolicy(mark_unavailable_after=3),
        )

        self.callbacks.poll_into(
            url=url,
            into=OpenMeteoCurrentWeatherResponse,
            extract=lambda resp: resp.current.wind_speed,
            target=self.wind_speed,
            every=self.config.poll_interval,
            on_error=PollErrorPolicy(mark_unavailable_after=3),
        )

        self.callbacks.poll_into(
            url=url,
            into=OpenMeteoCurrentWeatherResponse,
            extract=lambda resp: resp.current.cloud_cover,
            target=self.cloud_cover,
            every=self.config.poll_interval,
            on_error=PollErrorPolicy(mark_unavailable_after=3),
        )

        self.callbacks.poll_into(
            url=url,
            into=OpenMeteoCurrentWeatherResponse,
            extract=lambda resp: resp.current.weather_code,
            target=self.weather_code,
            every=self.config.poll_interval,
            on_error=PollErrorPolicy(mark_unavailable_after=3),
        )

        self.callbacks.poll_into(
            url=url,
            into=OpenMeteoCurrentWeatherResponse,
            extract=lambda resp: resp.current.weather_code_meaning,
            target=self.weather_description,
            every=self.config.poll_interval,
            on_error=PollErrorPolicy(mark_unavailable_after=3),
        )

        self.log.info(
            "Weather polling started: {lat},{lon} every {interval}",
            lat=self.config.latitude,
            lon=self.config.longitude,
            interval=self.config.poll_interval,
        )

    async def finalize(self) -> None:
        """Cleanup (polling is cancelled automatically on app reload)."""
        pass


# Wrapper dataclass for the API response structure.
# Open-Meteo returns {"current": {...}, "generationtime_ms": ...}
@deserialize
@dataclass(frozen=True)
class OpenMeteoCurrentWeatherResponse:
    current: OpenMeteoCurrentWeather


# Register the app with default location (override via config)
register_app(
    app_class=WeatherOpenMeteoApp,
    app_name="weather_openmeteo",
    config=WeatherOpenMeteoConfig(
        latitude=40.7128,  # New York (example)
        longitude=-74.0060,
        unit_system="metric",
    ),
)
```

## Location Auto-Detection (Optional)

To automatically fetch location from Home Assistant or Domovoy config:

```python
async def initialize(self) -> None:
    """Initialize with auto-detected location."""
    lat, lon = await self._get_location()

    # ... create sensors ...

    # ... register polling with lat/lon ...

async def _get_location(self) -> tuple[float, float]:
    """Fetch location from HA or Domovoy config."""
    # Try HA first
    if self.hass.is_enabled():
        try:
            config = await self.hass.get_ha_config()
            return config.latitude, config.longitude
        except Exception as e:
            self.log.warning("Failed to get HA location: {err}", err=e)

    # Fall back to Domovoy astral config
    from domovoy.core.configuration import get_main_config

    cfg = get_main_config()
    astral = cfg.get_astral_location()
    if astral:
        return astral.latitude, astral.longitude

    # Raise if no config available
    raise ValueError("Location not configured: set astral in config.yml or enable Home Assistant")
```

## Testing in Collect-Only Mode

To test the recipe without polling:

```bash
# Collect all created entities without running callbacks
domovoy collect --app-name weather_openmeteo

# Collect and dry-run (no callbacks, no saves)
domovoy collect --app-name weather_openmeteo --dry-run
```

## Sensor Attributes and Units

Each sensor carries standard Home Assistant attributes:

| Sensor                | Device Class  | Unit (metric) | Unit (imperial) | Notes                       |
| --------------------- | ------------- | ------------- | --------------- | --------------------------- |
| `temperature`         | `temperature` | °C            | °F              | From `temperature_2m` field |
| `humidity`            | `humidity`    | %             | %               | Relative humidity 0-100     |
| `wind_speed`          | –             | km/h          | mph             | From `wind_speed_10m`       |
| `cloud_cover`         | –             | %             | %               | Cloud cover 0-100           |
| `weather_code`        | –             | (numeric)     | (numeric)       | WMO weather code            |
| `weather_description` | –             | (text)        | (text)          | Human-readable condition    |

## Error Handling

- **Network failure**: Logged and sensor marked unavailable after 3 consecutive
  failures.
- **JSON parse error**: Logged; sensor unavailable-marked after 3 consecutive failures.
- **Bad location config**: App enters FAILED state on initialization.
- **HA down (in attached mode)**: Polling continues independently; if you query
  HA config once, it's cached.

## Extending the Recipe

To add more sensors:

1. Create another sensor via `create_sensor()`.
2. Register another `poll_into()` with a different `extract` lambda.

Example: wind direction (degrees):

```python
self.wind_direction = await self.servents.create_sensor(
    "wind_direction",
    "Wind Direction",
    icon="mdi:compass",
    unit_of_measurement="°",
)

self.callbacks.poll_into(
    url=url,
    into=OpenMeteoCurrentWeatherResponse,
    extract=lambda resp: resp.current.wind_direction,
    target=self.wind_direction,
    every=self.config.poll_interval,
    on_error=PollErrorPolicy(mark_unavailable_after=3),
)
```

## References

- [Open-Meteo API Docs](https://open-meteo.com/en/docs)
- [WMO Weather Code Reference](https://www.weatherapi.com/docs/weather_codes.aspx)
- [HTTP Plugin](../guides/http.md)
- [poll_into](../guides/http.md#scheduled-api-polling-into-entities-poll_into)
- [HA Core Config](../guides/hass.md#ha-core-config)
- [ServEnts Sensor Creation](../guides/servents.md#creating-entities)
