# Domovoy example: library usage
# What it does: registers a ready-made library app instead of defining a new
# AppBase subclass in this file.
# Entities you need:
# - binary_sensor.your_motion_sensor: "on" when motion is detected
# - light.your_light: the light to control
# Config values to change: entity IDs and off_after below.
# Run with: domovoy run-app examples/library_usage_apps.py
# Or copy into your configured app_path and run: domovoy validate

from __future__ import annotations

from domovoy.applications.registration import register_app
from domovoy.applications.types import Interval
from domovoy.library import MotionActivatedLight, MotionActivatedLightConfig
from domovoy.plugins.hass.domains import BinarySensorEntity, LightEntity

register_app(
    app_class=MotionActivatedLight,
    app_name="library_motion_light",
    config=MotionActivatedLightConfig(
        motion_sensor=BinarySensorEntity("binary_sensor.your_motion_sensor"),
        light=LightEntity("light.your_light"),
        off_after=Interval(minutes=5),
    ),
)
