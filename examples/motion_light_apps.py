# Domovoy example: motion light
# What it does: turns a light on after sustained motion, then turns it off a
# few seconds after motion clears.
# Entities you need:
# - binary_sensor.your_motion_sensor: "on" when motion is detected
# - light.your_light: the light to control
# Config values to change: entity IDs and the two Interval durations below.
# Run with: domovoy run-app examples/motion_light_apps.py
# Or copy into your configured app_path and run: domovoy validate

from __future__ import annotations

from dataclasses import dataclass, field

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app
from domovoy.applications.types import Interval
from domovoy.plugins.callbacks.timer_handle import TimerHandle
from domovoy.plugins.hass.domains import BinarySensorEntity, LightEntity


@dataclass(kw_only=True)
class MotionLightConfig(AppConfigBase):
    motion_sensor: BinarySensorEntity
    light: LightEntity
    motion_for: Interval = field(default_factory=lambda: Interval(seconds=2))
    off_delay: Interval = field(default_factory=lambda: Interval(seconds=5))


class MotionLight(AppBase[MotionLightConfig]):
    _off_timer: TimerHandle[[]] | None

    async def initialize(self) -> None:
        self._off_timer = None
        self.callbacks.listen_state(
            self.config.motion_sensor,
            self._on_motion_detected,
            to="on",
            for_=self.config.motion_for,
        )
        self.callbacks.listen_state(
            self.config.motion_sensor,
            self._on_motion_cleared,
            to="off",
        )

    async def _on_motion_detected(self) -> None:
        if self._off_timer is not None:
            self._off_timer.cancel()
        await self.hass.call_service("light.turn_on", entity_id=self.config.light)

    async def _on_motion_cleared(self) -> None:
        if self._off_timer is None:
            self._off_timer = self.callbacks.timer(self.config.off_delay, self._turn_light_off)
        else:
            self._off_timer.restart()

    async def _turn_light_off(self) -> None:
        await self.hass.call_service("light.turn_off", entity_id=self.config.light)


register_app(
    app_class=MotionLight,
    app_name="motion_light",
    config=MotionLightConfig(
        motion_sensor=BinarySensorEntity("binary_sensor.your_motion_sensor"),
        light=LightEntity("light.your_light"),
    ),
)
