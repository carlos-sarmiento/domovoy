"""Built-in "Domovoy Health" HA device.

This module implements a small internal app registered by the engine that
creates a "Domovoy Health" device in Home Assistant with sensors reflecting
engine state.  It productizes what ``apps/stats_apps.py`` hand-rolled.

Design notes
------------
- **Internal app pattern**: The health device is implemented as an ``AppBase``
  subclass with the reserved name ``"domovoy_health"``.  The engine registers
  it directly during ``start()`` — bypassing the normal ``app_suffix`` file
  check — so it lives in ``domovoy/`` rather than user ``apps/``.  This reuses
  the full plugin stack (servents, callbacks, hass) without duplicating wiring.
- **Entity IDs**: The device uses a global ``DeviceConfig``
  (``is_global=True, app_name="domovoy_health"``).  The ServEnts plugin
  prefixes each servent_id with ``global-domovoy_health-``, which the
  servents component maps to HA entity IDs of the form
  ``sensor.domovoy_apps_running``.
- **Push + periodic fallback**: The periodic timer (default 60 s) provides
  frequent updates.  The engine also calls ``schedule_update()`` on the running
  health-app instance after app-status changes and reload events so the device
  reflects reality without waiting for the timer.
- **HA-down tolerance**: All entity updates swallow exceptions so an HA
  outage never crashes the health app or propagates to the engine.
- **Disable flag**: Set ``health_device.enabled: false`` in ``config.yml`` to
  skip registration entirely.  The app is never constructed when disabled.
- **ServEnts absent**: If the servents HA component is missing the
  ``create_*`` calls will fail during ``initialize()``.  The exception marks
  the health app FAILED (not the engine) and logs a clear warning.  All
  other user apps continue normally.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from typing import Any

from servents.data_model.entity_configs import DeviceConfig

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppStatus
from domovoy.core.logging import get_logger
from domovoy.plugins.servents import ExtraConfig
from domovoy.plugins.servents.entities import ServEntBinarySensor, ServEntSensor

_log = get_logger(__name__)

# Reserved internal app name — must not be reused by user apps.
HEALTH_APP_NAME = "domovoy_health"

# Servent IDs (before the global-<app_name>- prefix is applied).
_SID_APPS_RUNNING = "apps_running"
_SID_APPS_FAILED = "apps_failed"
_SID_CALLBACK_COUNT = "callback_count"
_SID_HEALTHY = "healthy"
_SID_UPTIME = "uptime"
_SID_LAST_RELOAD = "last_reload"
_SID_VERSION = "version"


def _domovoy_version() -> str:
    try:
        return _pkg_version("domovoy")
    except PackageNotFoundError:
        return "unknown"


@dataclass(kw_only=True)
class HealthDeviceConfig(AppConfigBase):
    """Config for the internal Domovoy-Health app.

    Normally constructed from ``MainConfig.health_device`` and injected by
    the engine; users should not construct this directly.
    """

    device_name: str = "Domovoy"
    update_interval_seconds: int = 60


class DomovoyHealthApp(AppBase[HealthDeviceConfig]):
    """Internal app that owns the Domovoy Health device in Home Assistant.

    Created and registered by the engine during ``start()`` when
    ``health_device.enabled`` is ``True`` and Home Assistant is configured.

    The ``schedule_update()`` method is the engine's hook for push updates: it
    schedules an immediate update callback (run_in(0)) so that app-failure and
    reload events are reflected without waiting for the periodic timer.
    """

    _sensor_apps_running: ServEntSensor
    _sensor_apps_failed: ServEntSensor
    _sensor_callback_count: ServEntSensor
    _binary_sensor_healthy: ServEntBinarySensor
    _sensor_uptime: ServEntSensor
    _sensor_last_reload: ServEntSensor
    _sensor_version: ServEntSensor

    async def initialize(self) -> None:
        device_name = self.config.device_name
        ver = _domovoy_version()

        global_device = DeviceConfig(
            device_id=HEALTH_APP_NAME,
            name=device_name,
            model="Domovoy Engine",
            manufacturer="Domovoy",
            version=ver,
            is_global=True,
            app_name=HEALTH_APP_NAME,
        )
        global_creation_config = ExtraConfig(
            device_config=global_device,
            wait_for_creation=False,
            # The health-device entities represent the engine itself; they
            # should not be auto-flagged unavailable when the health app
            # terminates during a clean engine shutdown.
            auto_unavailable=False,
        )

        self._sensor_apps_running = await self.servents.create_sensor(
            _SID_APPS_RUNNING,
            "Apps Running",
            default_state=0,
            entity_category="diagnostic",
            state_class="measurement",
            creation_config=global_creation_config,
        )
        self._sensor_apps_failed = await self.servents.create_sensor(
            _SID_APPS_FAILED,
            "Apps Failed",
            default_state=0,
            entity_category="diagnostic",
            state_class="measurement",
            creation_config=global_creation_config,
        )
        self._sensor_callback_count = await self.servents.create_sensor(
            _SID_CALLBACK_COUNT,
            "Callback Count",
            default_state=0,
            entity_category="diagnostic",
            state_class="measurement",
            creation_config=global_creation_config,
        )
        self._binary_sensor_healthy = await self.servents.create_binary_sensor(
            _SID_HEALTHY,
            "Healthy",
            default_state=False,
            device_class="problem",
            entity_category="diagnostic",
            creation_config=global_creation_config,
        )
        self._sensor_uptime = await self.servents.create_sensor(
            _SID_UPTIME,
            "Uptime",
            default_state=0,
            entity_category="diagnostic",
            device_class="duration",
            unit_of_measurement="s",
            state_class="total_increasing",
            creation_config=global_creation_config,
        )
        self._sensor_last_reload = await self.servents.create_sensor(
            _SID_LAST_RELOAD,
            "Last Reload",
            default_state=None,
            entity_category="diagnostic",
            creation_config=global_creation_config,
        )
        self._sensor_version = await self.servents.create_sensor(
            _SID_VERSION,
            "Version",
            default_state=ver,
            entity_category="diagnostic",
            creation_config=global_creation_config,
        )

        # Periodic fallback update.
        interval = Interval(seconds=self.config.update_interval_seconds)
        self.callbacks.run_every(interval, self._update)

        # Push an initial snapshot as soon as we are running.
        await self._update()

    async def finalize(self) -> None:
        pass

    def schedule_update(self) -> None:
        """Request an immediate sensor push from external engine hooks.

        Safe to call from synchronous code (engine lifecycle callbacks).  The
        actual HA writes happen asynchronously; this method only schedules the
        task and returns immediately.
        """
        self.callbacks.run_in(Interval(seconds=0), self._update)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _update(self) -> None:
        """Snapshot engine state and push it to all health-device entities."""
        try:
            await self._do_update()
        except Exception as exc:  # HA down must not crash the health app
            self.log.warning(
                "Health device update failed (HA may be down): {error}",
                error=exc,
            )

    async def _do_update(self) -> None:
        from domovoy.core.engine.active_engine import get_active_engine  # noqa: PLC0415 -- avoids circular import

        engine = get_active_engine()
        stats = engine.get_stats()
        running_apps: list[str] = stats.apps_per_status.get(AppStatus.RUNNING, [])
        failed_apps: list[str] = stats.apps_per_status.get(AppStatus.FAILED, [])

        # Exclude the health app itself from counts.
        running_count = sum(1 for n in running_apps if n != HEALTH_APP_NAME)
        failed_names = [n for n in failed_apps if n != HEALTH_APP_NAME]
        failed_count = len(failed_names)

        # Callback count across all user apps.
        all_apps: dict[str, Any] = await engine.get_all_apps_by_name_for_health()
        callback_count = sum(
            len(w.scheduler_callbacks) + len(w.event_callbacks) + len(w.webhook_callbacks) + len(w.mqtt_callbacks)
            for name, w in all_apps.items()
            if name != HEALTH_APP_NAME
        )

        # Engine uptime.
        uptime_s = int(engine.get_uptime_seconds())

        # Last reload summary.
        last_reload = engine.get_last_reload()
        last_reload_str = last_reload.summary_line() if last_reload is not None else None

        # PROBLEM class: on = problem (any failed app).
        has_problem = failed_count > 0

        await self._sensor_apps_running.set_to(running_count)
        await self._sensor_apps_failed.set_to(
            failed_count,
            attributes={"failed_app_names": failed_names} if failed_names else {},
        )
        await self._sensor_callback_count.set_to(callback_count)
        await self._binary_sensor_healthy.set_to(has_problem)
        await self._sensor_uptime.set_to(uptime_s)
        await self._sensor_last_reload.set_to(last_reload_str)
        await self._sensor_version.set_to(_domovoy_version())
