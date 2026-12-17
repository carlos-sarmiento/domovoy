"""Door-left-open alert library app.

Sends an actionable mobile notification when a door has been left open for
longer than a configurable threshold.  The user can acknowledge the alert by
tapping an action button in the notification.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.types import Interval
from domovoy.plugins.callbacks.timer_handle import TimerHandle
from domovoy.plugins.hass.types import EntityID


@dataclass(kw_only=True)
class DoorOpenAlertConfig(AppConfigBase):
    """Configuration for :class:`DoorOpenAlert`.

    Attributes
    ----------
    door_sensor:
        Binary sensor entity that is ``"on"`` when the door is open.
    open_for:
        How long the door must be open before an alert is sent.
    notify_service:
        HA mobile notify service name (with or without ``notify.`` prefix).
    message:
        Notification body.
    title:
        Notification title.
    close_action:
        Label for the "close the door" action button.
    ignore_action:
        Label for the "dismiss" action button.
    ask_timeout:
        How long to wait for the user to respond before giving up.

    """

    door_sensor: EntityID
    open_for: Interval = field(default_factory=lambda: Interval(minutes=5))
    notify_service: str = "notify.mobile_app_phone"
    message: str = "Door has been left open."
    title: str = "Door Alert"
    close_action: str = "Close it"
    ignore_action: str = "Ignore"
    ask_timeout: Interval = field(default_factory=lambda: Interval(minutes=5))


class DoorOpenAlert(AppBase[DoorOpenAlertConfig]):
    """Send an actionable notification when a door has been left open.

    Register this app from your ``*_apps.py`` file::

        from domovoy.library import DoorOpenAlert, DoorOpenAlertConfig
        from domovoy.applications.registration import register_app

        register_app(
            app_class=DoorOpenAlert,
            app_name="front_door_alert",
            config=DoorOpenAlertConfig(
                door_sensor=entities.binary_sensor.front_door,
                open_for=Interval(minutes=5),
                notify_service="notify.mobile_app_phone",
                message="Front door has been left open.",
            ),
        )

    """

    _open_timer: TimerHandle[Any] | None

    async def initialize(self) -> None:
        self._open_timer = None

        # immediate=True so a door already open at startup / after a hot reload
        # starts the alert timer (the immediate fire still respects to="on", so
        # it only starts the timer when the door is currently open).
        self.callbacks.listen_state(
            self.config.door_sensor,
            self._on_door_opened,
            to="on",
            immediate=True,
        )

        self.callbacks.listen_state(
            self.config.door_sensor,
            self._on_door_closed,
            to="off",
        )

        self.log.info(
            "DoorOpenAlert initialised: sensor={sensor}, open_for={open_for}",
            sensor=self.config.door_sensor,
            open_for=self.config.open_for,
        )

    # ------------------------------------------------------------------
    # Callbacks
    # ------------------------------------------------------------------

    async def _on_door_opened(self, **_kwargs: Any) -> None:  # noqa: ANN401
        """Door has opened — start the alert timer."""
        self.log.debug("Door opened; starting {open_for} timer", open_for=self.config.open_for)
        if self._open_timer is None:
            self._open_timer = self.callbacks.timer(  # type: ignore[assignment]
                self.config.open_for,
                self._on_timer_fired,
            )
        else:
            self._open_timer.restart()

    async def _on_door_closed(self, **_kwargs: Any) -> None:  # noqa: ANN401
        """Door has closed — cancel the pending alert timer."""
        if self._open_timer is not None and self._open_timer.is_active:
            self._open_timer.cancel()
            self.log.debug("Door closed before alert; timer cancelled")

    async def _on_timer_fired(self, **_kwargs: Any) -> None:  # noqa: ANN401
        """Timer elapsed — the door is still open; send the alert."""
        if not self.hass.is_enabled():
            self.log.warning("HA is not configured; cannot send door-open alert")
            return

        self.log.info("Door still open after {open_for}; sending alert", open_for=self.config.open_for)

        notifier = self.hass.notify(self.config.notify_service)
        response = await notifier.ask(
            self.config.message,
            actions=[self.config.close_action, self.config.ignore_action],
            title=self.config.title,
            timeout=self.config.ask_timeout,
        )

        if response is None:
            self.log.info("Door alert timed out with no response")
        else:
            self.log.info("Door alert response: {response}", response=response)
