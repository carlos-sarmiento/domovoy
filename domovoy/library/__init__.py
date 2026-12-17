"""Domovoy App Library.

A collection of ready-to-use :class:`~domovoy.applications.AppBase` subclasses
for common home automation patterns.  Import the class and its config dataclass,
then register via the normal :func:`~domovoy.applications.registration.register_app`
call from your ``*_apps.py`` file — the library ships classes only, not
registrations.

Available apps:

- :class:`~domovoy.library.motion_light.MotionActivatedLight` /
  :class:`~domovoy.library.motion_light.MotionActivatedLightConfig`
- :class:`~domovoy.library.door_open_alert.DoorOpenAlert` /
  :class:`~domovoy.library.door_open_alert.DoorOpenAlertConfig`
- :class:`~domovoy.library.leak_alert.LeakAlert` /
  :class:`~domovoy.library.leak_alert.LeakAlertConfig`
- :class:`~domovoy.library.battery_monitor.BatteryMonitor` /
  :class:`~domovoy.library.battery_monitor.BatteryMonitorConfig`

Quick start::

    from domovoy.library import MotionActivatedLight, MotionActivatedLightConfig
    from domovoy.applications.registration import register_app
    from domovoy.applications.types import Interval

    register_app(
        app_class=MotionActivatedLight,
        app_name="hall_motion_light",
        config=MotionActivatedLightConfig(
            motion_sensor=entities.binary_sensor.hall_motion,
            light=entities.light.hall,
            off_after=Interval(minutes=5),
        ),
    )

"""

from __future__ import annotations

from domovoy.library.battery_monitor import BatteryMonitor, BatteryMonitorConfig
from domovoy.library.door_open_alert import DoorOpenAlert, DoorOpenAlertConfig
from domovoy.library.leak_alert import LeakAlert, LeakAlertConfig
from domovoy.library.motion_light import MotionActivatedLight, MotionActivatedLightConfig

__all__ = [
    "BatteryMonitor",
    "BatteryMonitorConfig",
    "DoorOpenAlert",
    "DoorOpenAlertConfig",
    "LeakAlert",
    "LeakAlertConfig",
    "MotionActivatedLight",
    "MotionActivatedLightConfig",
]
