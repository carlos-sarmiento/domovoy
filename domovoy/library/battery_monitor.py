"""Battery monitor library app.

Periodically checks a list of battery sensors and sends a push notification
for any that fall below a configurable threshold.  A per-entity cooldown
prevents repeated alerts for the same device.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.types import Interval
from domovoy.plugins.hass.types import EntityID


@dataclass(kw_only=True)
class BatteryMonitorConfig(AppConfigBase):
    """Configuration for :class:`BatteryMonitor`.

    Attributes
    ----------
    sensors:
        List of battery sensor entities.  Each should report a numeric value
        from 0 to 100 representing the percentage charge remaining.
    threshold:
        Send an alert when a battery reads at or below this percentage.
    notify_service:
        HA mobile notify service name (with or without ``notify.`` prefix).
    check_interval:
        How often to check all sensors.
    cooldown_per_entity:
        Minimum time between repeated alerts for the same entity.  Alerts
        are suppressed within this window to prevent daily spam when a
        battery is just barely below threshold.

    """

    sensors: list[EntityID]
    threshold: float = 20.0
    notify_service: str = "notify.mobile_app_phone"
    check_interval: Interval = field(default_factory=lambda: Interval(hours=6))
    cooldown_per_entity: Interval = field(default_factory=lambda: Interval(hours=24))


class BatteryMonitor(AppBase[BatteryMonitorConfig]):
    """Periodically check battery levels and alert when any fall below threshold.

    Register this app from your ``*_apps.py`` file::

        from domovoy.library import BatteryMonitor, BatteryMonitorConfig
        from domovoy.applications.registration import register_app

        register_app(
            app_class=BatteryMonitor,
            app_name="battery_monitor",
            config=BatteryMonitorConfig(
                sensors=[
                    entities.sensor.front_door_sensor_battery,
                    entities.sensor.motion_hall_battery,
                ],
                threshold=20.0,
                notify_service="notify.mobile_app_phone",
            ),
        )

    """

    # Maps entity_id string → last alert datetime
    _last_alerted: dict[str, datetime.datetime]

    async def initialize(self) -> None:
        self._last_alerted = {}

        self.callbacks.run_every(
            self.config.check_interval,
            self._check_batteries,
        )

        self.log.info(
            "BatteryMonitor initialised: {count} sensors, threshold={threshold}%,"
            " check_interval={check_interval}",
            count=len(self.config.sensors),
            threshold=self.config.threshold,
            check_interval=self.config.check_interval,
        )

    # ------------------------------------------------------------------
    # Callbacks
    # ------------------------------------------------------------------

    async def _check_batteries(self, **_kwargs: Any) -> None:  # noqa: ANN401
        """Scheduled callback: check all sensors and alert for low batteries."""
        if not self.hass.is_enabled():
            self.log.debug("HA not configured; skipping battery check")
            return

        now = datetime.datetime.now(tz=datetime.UTC)
        cooldown_seconds = self.config.cooldown_per_entity.total_seconds()

        for sensor in self.config.sensors:
            entity_key = str(sensor)

            # Parse the battery level
            try:
                raw = self.hass.get_state_raw(sensor)
                level = float(str(raw))
            except (TypeError, ValueError, Exception):
                self.log.debug("Could not read battery level for {sensor}", sensor=sensor)
                continue

            if level > self.config.threshold:
                continue

            # Check cooldown
            last = self._last_alerted.get(entity_key)
            if last is not None:
                elapsed = (now - last).total_seconds()
                if elapsed < cooldown_seconds:
                    self.log.debug(
                        "Battery alert for {sensor} suppressed by cooldown",
                        sensor=sensor,
                    )
                    continue

            # Send alert
            self._last_alerted[entity_key] = now
            await self._send_alert(sensor, level)

    async def _send_alert(self, sensor: EntityID, level: float) -> None:
        """Send a low-battery notification for the given sensor."""
        self.log.warning(
            "Low battery on {sensor}: {level:.0f}%",
            sensor=sensor,
            level=level,
        )
        notifier = self.hass.notify(self.config.notify_service)
        await notifier.send(
            f"Battery low: {sensor} at {level:.0f}%",
            title="Battery Alert",
        )
