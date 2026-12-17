# Domovoy example: standalone poller
# What it does: polls a JSON HTTP endpoint into a ServEnt sensor and sends a
# startup notification through Domovoy's HA-independent notify plugin.
# Entities you need: ServEnts if you want the polled value mirrored into HA.
# Config values to change: URL, params, notify channel, and poll interval below.
# Run with: domovoy run-app examples/standalone_poller_apps.py
# Or copy into your configured app_path and run: domovoy validate

from __future__ import annotations

from dataclasses import dataclass, field

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app
from domovoy.applications.types import Interval
from domovoy.plugins.callbacks.poll_into import PollErrorPolicy
from domovoy.plugins.hass.types import HassValue
from domovoy.plugins.servents.entities import ServEntSensor


def extract_temperature(payload: object) -> HassValue:
    if not isinstance(payload, dict):
        return "unknown"
    current = payload.get("current")
    if not isinstance(current, dict):
        return "unknown"
    value = current.get("temperature_2m")
    if isinstance(value, int | float | str | bool):
        return value
    return "unknown"


@dataclass(kw_only=True)
class StandalonePollerConfig(AppConfigBase):
    url: str = "https://api.open-meteo.com/v1/forecast"
    latitude: str = "41.8781"
    longitude: str = "-87.6298"
    notify_channel: str = "default"
    poll_every: Interval = field(default_factory=lambda: Interval(minutes=15))


class StandalonePoller(AppBase[StandalonePollerConfig]):
    temperature: ServEntSensor

    async def initialize(self) -> None:
        self.temperature = await self.servents.create_sensor(
            "outside_temperature",
            "Outside Temperature",
            unit_of_measurement="degC",
        )
        self.callbacks.poll_into(
            url=self.config.url,
            params={
                "latitude": self.config.latitude,
                "longitude": self.config.longitude,
                "current": "temperature_2m",
            },
            target=self.temperature,
            every=self.config.poll_every,
            extract=extract_temperature,
            on_error=PollErrorPolicy(mark_unavailable_after=3),
            start="now",
        )
        await self.notify.send(
            "Standalone poller started.",
            channel=self.config.notify_channel,
            urgent=False,
        )


register_app(
    app_class=StandalonePoller,
    app_name="standalone_poller",
    config=StandalonePollerConfig(),
)
