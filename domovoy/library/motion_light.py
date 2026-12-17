"""Motion-activated light library app.

Turns one or more lights on when motion is detected and off after a
configurable delay.  An optional lux gate suppresses turn-on when the
ambient brightness already exceeds a threshold.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.types import Interval
from domovoy.plugins.callbacks.timer_handle import TimerHandle
from domovoy.plugins.hass.types import EntityID


@dataclass(kw_only=True)
class MotionActivatedLightConfig(AppConfigBase):
    """Configuration for :class:`MotionActivatedLight`.

    Attributes
    ----------
    motion_sensor:
        Binary sensor entity that goes ``"on"`` when motion is detected.
    light:
        Light entity (or list of light entities) to control.
    off_after:
        How long to leave the light(s) on after motion stops being detected.
        The timer is restarted on every motion event so continuous motion
        never turns the light off.
    only_below_lux:
        When set, turn-on is suppressed if the lux sensor reads higher than
        this value.  Use this to avoid turning lights on in a bright room.
        Requires :attr:`lux_sensor` to be set.
    lux_sensor:
        Sensor entity reporting the ambient lux level.  Required when
        :attr:`only_below_lux` is set.

    """

    motion_sensor: EntityID
    light: EntityID | list[EntityID]
    off_after: Interval = field(default_factory=lambda: Interval(minutes=5))
    only_below_lux: float | None = None
    lux_sensor: EntityID | None = None


class MotionActivatedLight(AppBase[MotionActivatedLightConfig]):
    """Turn light(s) on when motion is detected; off after a configurable delay.

    Register this app from your ``*_apps.py`` file::

        from domovoy.library import MotionActivatedLight, MotionActivatedLightConfig
        from domovoy.applications.registration import register_app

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

    _off_timer: TimerHandle[Any] | None

    async def initialize(self) -> None:
        if self.config.only_below_lux is not None and self.config.lux_sensor is None:
            msg = "lux_sensor must be set when only_below_lux is configured"
            raise ValueError(msg)

        self._off_timer = None

        # Listen for motion detected (binary_sensor → "on").
        # immediate=True so motion already active at startup / after a hot
        # reload turns the light on (the immediate fire still respects to="on").
        self.callbacks.listen_state(
            self.config.motion_sensor,
            self._on_motion_detected,
            to="on",
            immediate=True,
        )

        # Listen for motion cleared (binary_sensor → "off")
        self.callbacks.listen_state(
            self.config.motion_sensor,
            self._on_motion_cleared,
            to="off",
        )

        self.log.info(
            "MotionActivatedLight initialised: sensor={sensor}, light={light}, off_after={off}",
            sensor=self.config.motion_sensor,
            light=self.config.light,
            off=self.config.off_after,
        )

    # ------------------------------------------------------------------
    # Callbacks
    # ------------------------------------------------------------------

    async def _on_motion_detected(self, **_kwargs: Any) -> None:  # noqa: ANN401
        """Handle motion-detected transition."""
        if not self._lux_gate_passes():
            self.log.debug("Lux gate blocked turn-on (ambient brightness is sufficient)")
            return

        await self._turn_on()
        self._restart_off_timer()

    async def _on_motion_cleared(self, **_kwargs: Any) -> None:  # noqa: ANN401
        """Handle motion-cleared transition — restart the off timer."""
        self._restart_off_timer()

    async def _turn_off_callback(self, **_kwargs: Any) -> None:  # noqa: ANN401
        """Timer callback: turn the light(s) off."""
        await self._turn_off()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _lux_gate_passes(self) -> bool:
        """Return True when the light should be turned on (lux is low enough)."""
        if self.config.only_below_lux is None or self.config.lux_sensor is None:
            return True

        if not self.hass.is_enabled():
            # Cannot read lux without HA; allow turn-on.
            return True

        try:
            raw = self.hass.get_state_raw(self.config.lux_sensor)
            lux = float(str(raw))
        except (TypeError, ValueError):
            # State is unavailable or not numeric — allow turn-on.
            self.log.warning(
                "Could not read lux from {sensor}, allowing turn-on",
                sensor=self.config.lux_sensor,
            )
            return True

        return lux < self.config.only_below_lux

    def _lights(self) -> list[EntityID]:
        """Return the configured light(s) as a flat list."""
        if isinstance(self.config.light, list):
            return self.config.light
        return [self.config.light]

    async def _turn_on(self) -> None:
        if not self.hass.is_enabled():
            return
        for light in self._lights():
            await self.hass.call_service("light.turn_on", entity_id=light)
        self.log.info("Turned on: {lights}", lights=self._lights())

    async def _turn_off(self) -> None:
        if not self.hass.is_enabled():
            return
        for light in self._lights():
            await self.hass.call_service("light.turn_off", entity_id=light)
        self.log.info("Turned off: {lights}", lights=self._lights())

    def _restart_off_timer(self) -> None:
        """Start or restart the off timer."""
        if self._off_timer is None:
            self._off_timer = self.callbacks.timer(  # type: ignore[assignment]
                self.config.off_after,
                self._turn_off_callback,
            )
        else:
            self._off_timer.restart()
