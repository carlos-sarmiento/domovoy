"""Water-leak alert library app.

Sends a (optionally critical) mobile push notification when a moisture or
leak sensor transitions to ``"on"`` or ``"wet"``.  A configurable cooldown
prevents notification spam when the sensor oscillates.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.types import Interval
from domovoy.plugins.hass.types import EntityID


@dataclass(kw_only=True)
class LeakAlertConfig(AppConfigBase):
    """Configuration for :class:`LeakAlert`.

    Attributes
    ----------
    moisture_sensor:
        Binary sensor or sensor entity; state ``"on"`` or ``"wet"`` means a
        leak has been detected.
    notify_service:
        HA mobile notify service name (with or without ``notify.`` prefix).
    message:
        Notification body.
    title:
        Notification title.
    critical:
        When ``True``, use a critical iOS push notification (breaks through
        Do Not Disturb) and set Android priority to high.
    cooldown:
        Minimum time between repeated alerts for the same sensor.  If the
        sensor transitions wet again within this window the alert is
        suppressed.

    """

    moisture_sensor: EntityID
    notify_service: str = "notify.mobile_app_phone"
    message: str = "Water leak detected!"
    title: str = "Leak Alert"
    critical: bool = True
    cooldown: Interval = field(default_factory=lambda: Interval(hours=1))


class LeakAlert(AppBase[LeakAlertConfig]):
    """Send a critical push notification when a moisture sensor detects a leak.

    Register this app from your ``*_apps.py`` file::

        from domovoy.library import LeakAlert, LeakAlertConfig
        from domovoy.applications.registration import register_app

        register_app(
            app_class=LeakAlert,
            app_name="kitchen_leak",
            config=LeakAlertConfig(
                moisture_sensor=entities.binary_sensor.kitchen_moisture,
                message="Kitchen water leak detected!",
                critical=True,
            ),
        )

    """

    _last_alerted: datetime.datetime | None

    async def initialize(self) -> None:
        self._last_alerted = None

        # Listen for both "on" (binary sensor) and "wet" (some moisture sensors).
        # immediate=True so a leak already present at startup / after a hot
        # reload is alerted (the immediate fire still respects the to= filter,
        # so it only fires when the sensor is currently wet).
        self.callbacks.listen_state(
            self.config.moisture_sensor,
            self._on_leak_detected,
            to="on",
            immediate=True,
        )
        self.callbacks.listen_state(
            self.config.moisture_sensor,
            self._on_leak_detected,
            to="wet",
            immediate=True,
        )

        self.log.info(
            "LeakAlert initialised: sensor={sensor}, cooldown={cooldown}",
            sensor=self.config.moisture_sensor,
            cooldown=self.config.cooldown,
        )

    # ------------------------------------------------------------------
    # Callbacks
    # ------------------------------------------------------------------

    async def _on_leak_detected(self, **_kwargs: Any) -> None:  # noqa: ANN401
        """Moisture sensor tripped — send a notification unless in cooldown."""
        now = datetime.datetime.now(tz=datetime.UTC)

        if self._last_alerted is not None:
            elapsed = (now - self._last_alerted).total_seconds()
            cooldown_seconds = self.config.cooldown.total_seconds()
            if elapsed < cooldown_seconds:
                remaining = cooldown_seconds - elapsed
                self.log.debug(
                    "Leak alert suppressed by cooldown ({remaining:.0f}s remaining)",
                    remaining=remaining,
                )
                return

        if not self.hass.is_enabled():
            # Don't consume the cooldown slot when we couldn't actually alert —
            # otherwise a leak that arrives while HA is briefly down suppresses
            # the retry once HA reconnects.
            self.log.warning("HA is not configured; cannot send leak alert")
            return

        self._last_alerted = now

        self.log.warning(
            "LEAK DETECTED: {sensor}",
            sensor=self.config.moisture_sensor,
        )

        notifier = self.hass.notify(self.config.notify_service)
        await notifier.send(
            self.config.message,
            title=self.config.title,
            critical=self.config.critical,
        )
