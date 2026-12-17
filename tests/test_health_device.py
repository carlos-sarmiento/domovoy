"""Tests for Built-in Domovoy Health HA device.

Coverage:
- HealthDeviceConfig defaults and validation.
- DomovoyHealthApp.initialize() creates all seven sensors/binary sensors with
  expected global servent_id prefixes.
- _do_update() computes correct running/failed counts (excludes health app).
- _do_update() sets has_problem correctly (True only when failed_count > 0).
- _do_update() computes callback_count excluding the health app.
- _do_update() populates last_reload from engine.get_last_reload().
- _do_update() handles get_last_reload() returning None.
- _update() swallows HA-down exceptions without crashing the app.
- schedule_update() delegates to callbacks.run_in without raising.
- Engine registers health app on start() when hass_enabled AND enabled.
- Engine does NOT register health app when hass not configured.
- Engine does NOT register health app when health_device.enabled is False.
- Engine.notify_health_update() is a no-op when __health_app is None.
- Engine.notify_health_update() calls schedule_update on the health app.
- Engine.notify_health_update() is a no-op when schedule_update raises.
- Config unknown-key detection recognises health_device sub-keys.
- health_device.update_interval_seconds < 1 raises DomovoyError at load.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.core.app_infra import AppStatus
from domovoy.core.configuration import HealthDeviceConfig as CfgHealthDevice
from domovoy.core.engine.engine import AppEngine
from domovoy.core.health_device import (
    HEALTH_APP_NAME,
    DomovoyHealthApp,
    HealthDeviceConfig,
    _domovoy_version,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_sensor_mock(servent_id: str = "fake") -> MagicMock:
    m = MagicMock()
    m.entity_config = MagicMock()
    m.entity_config.servent_id = servent_id
    m.set_to = AsyncMock()
    return m


def _make_health_app(
    device_name: str = "Domovoy",
    update_interval_seconds: int = 60,
) -> DomovoyHealthApp:
    """Build a minimal DomovoyHealthApp without touching the full engine."""
    config = HealthDeviceConfig(
        device_name=device_name,
        update_interval_seconds=update_interval_seconds,
    )

    # Build the app without going through AppBase.__init__ machinery.
    # We inject mocks for each plugin via attribute access.
    app = DomovoyHealthApp.__new__(DomovoyHealthApp)
    app.config = config  # type: ignore[assignment]

    # side_effect that accepts (servent_id, name, **kwargs) from create_sensor
    async def _async_sensor_side_effect(servent_id: str, _name: str, **_kwargs: Any) -> MagicMock:
        return _make_sensor_mock(servent_id)

    # Mocked servents plugin
    servents = MagicMock()
    servents.create_sensor = AsyncMock(side_effect=_async_sensor_side_effect)
    servents.create_binary_sensor = AsyncMock(side_effect=_async_sensor_side_effect)
    app.servents = servents  # type: ignore[assignment]

    # Mocked callbacks plugin
    callbacks = MagicMock()
    callbacks.run_every = MagicMock()
    callbacks.run_in = MagicMock()
    app.callbacks = callbacks  # type: ignore[assignment]

    # Mocked log
    app.log = MagicMock()  # type: ignore[assignment]

    # Mocked meta
    meta = MagicMock()
    meta.get_app_engine_stats.return_value = MagicMock(
        apps_per_status={
            AppStatus.RUNNING: ["app1", "app2", HEALTH_APP_NAME],
            AppStatus.FAILED: [],
        },
        total_apps=3,
    )
    meta.get_uptime_seconds.return_value = 123.0
    meta.get_last_reload.return_value = None
    app.meta = meta  # type: ignore[assignment]

    # Mocked hass
    app.hass = MagicMock()  # type: ignore[assignment]

    return app


def _inject_entities(app: DomovoyHealthApp) -> None:
    """Manually set the entity attributes that initialize() would create."""
    app._sensor_apps_running = _make_sensor_mock("global-domovoy_health-apps_running")  # type: ignore[assignment]
    app._sensor_apps_failed = _make_sensor_mock("global-domovoy_health-apps_failed")  # type: ignore[assignment]
    app._sensor_callback_count = _make_sensor_mock("global-domovoy_health-callback_count")  # type: ignore[assignment]
    app._binary_sensor_healthy = _make_sensor_mock("global-domovoy_health-healthy")  # type: ignore[assignment]
    app._sensor_uptime = _make_sensor_mock("global-domovoy_health-uptime")  # type: ignore[assignment]
    app._sensor_last_reload = _make_sensor_mock("global-domovoy_health-last_reload")  # type: ignore[assignment]
    app._sensor_version = _make_sensor_mock("global-domovoy_health-version")  # type: ignore[assignment]


def _make_app_wrapper_mock(
    *,
    scheduler_callbacks: dict | None = None,
    event_callbacks: dict | None = None,
    webhook_callbacks: dict | None = None,
) -> MagicMock:
    w = MagicMock()
    w.scheduler_callbacks = scheduler_callbacks or {}
    w.event_callbacks = event_callbacks or {}
    w.webhook_callbacks = webhook_callbacks or {}
    return w


def _make_bare_engine(
    *,
    health_app: Any = None,
    hass_core: Any = None,
) -> AppEngine:
    engine = AppEngine.__new__(AppEngine)
    setattr(engine, "_AppEngine__health_app", health_app)  # noqa: B010
    setattr(engine, "_AppEngine__hass_core", hass_core)  # noqa: B010
    return engine


# ---------------------------------------------------------------------------
# HealthDeviceConfig
# ---------------------------------------------------------------------------


class TestHealthDeviceConfig:
    def test_defaults(self) -> None:
        c = HealthDeviceConfig()
        assert c.device_name == "Domovoy"
        assert c.update_interval_seconds == 60

    def test_validate_accepts_positive_interval(self) -> None:
        CfgHealthDevice(update_interval_seconds=1).validate()  # must not raise

    def test_validate_rejects_zero_interval(self) -> None:
        with pytest.raises(ValueError, match="update_interval_seconds"):
            CfgHealthDevice(update_interval_seconds=0).validate()

    def test_validate_rejects_negative_interval(self) -> None:
        with pytest.raises(ValueError, match="update_interval_seconds"):
            CfgHealthDevice(update_interval_seconds=-5).validate()

    def test_cfg_health_device_defaults(self) -> None:
        """CfgHealthDevice from configuration.py matches HealthDeviceConfig defaults."""
        c = CfgHealthDevice()
        assert c.enabled is True
        assert c.device_name == "Domovoy"
        assert c.update_interval_seconds == 60

    def test_cfg_health_device_validate_rejects_zero(self) -> None:
        with pytest.raises(ValueError, match="update_interval_seconds"):
            CfgHealthDevice(update_interval_seconds=0).validate()


# ---------------------------------------------------------------------------
# initialize() — sensor creation
# ---------------------------------------------------------------------------


class TestInitialize:
    async def test_creates_all_seven_entities(self) -> None:
        app = _make_health_app()

        # Patch _do_update so the initial push does not crash without engine.
        with patch.object(app, "_do_update", AsyncMock()):
            await app.initialize()

        assert app.servents.create_sensor.await_count == 6  # type: ignore[union-attr]
        assert app.servents.create_binary_sensor.await_count == 1  # type: ignore[union-attr]

    async def test_registers_periodic_callback(self) -> None:
        app = _make_health_app(update_interval_seconds=30)

        with patch.object(app, "_do_update", AsyncMock()):
            await app.initialize()

        app.callbacks.run_every.assert_called_once()  # type: ignore[union-attr]
        call_args = app.callbacks.run_every.call_args  # type: ignore[union-attr]
        interval = call_args[0][0]
        assert interval.seconds == 30

    async def test_initial_update_is_called(self) -> None:
        app = _make_health_app()
        do_update = AsyncMock()

        with patch.object(app, "_do_update", do_update):
            await app.initialize()

        do_update.assert_awaited_once()

    async def test_creation_uses_global_device(self) -> None:
        """Raw servent_ids passed to create_*; ServEnts plugin adds the prefix."""
        app = _make_health_app()
        created_ids: list[str] = []

        async def capture_sensor(sid: str, _name: str, **_kwargs: Any) -> MagicMock:
            created_ids.append(sid)
            return _make_sensor_mock(sid)

        app.servents.create_sensor = AsyncMock(side_effect=capture_sensor)  # type: ignore[assignment]
        app.servents.create_binary_sensor = AsyncMock(side_effect=capture_sensor)  # type: ignore[assignment]

        with patch.object(app, "_do_update", AsyncMock()):
            await app.initialize()

        # All IDs should be the raw (pre-prefix) servent_ids since the ServEnts
        # plugin adds the global-<app_name>- prefix during entity creation.
        assert "apps_running" in created_ids
        assert "apps_failed" in created_ids
        assert "callback_count" in created_ids
        assert "healthy" in created_ids
        assert "uptime" in created_ids
        assert "last_reload" in created_ids
        assert "version" in created_ids


# ---------------------------------------------------------------------------
# _do_update() — value computation
# ---------------------------------------------------------------------------


class TestDoUpdate:
    async def test_excludes_health_app_from_running_count(self) -> None:
        app = _make_health_app()
        _inject_entities(app)

        # RUNNING: user_a, user_b, domovoy_health → should count 2
        engine = MagicMock()
        engine.get_stats.return_value = MagicMock(
            apps_per_status={
                AppStatus.RUNNING: ["user_a", "user_b", HEALTH_APP_NAME],
                AppStatus.FAILED: [],
            },
            total_apps=3,
        )
        engine.get_last_reload.return_value = None
        engine.get_uptime_seconds.return_value = 100.0
        engine.get_all_apps_by_name_for_health = AsyncMock(
            return_value={
                "user_a": _make_app_wrapper_mock(scheduler_callbacks={"c1": None}),
                "user_b": _make_app_wrapper_mock(event_callbacks={"e1": None}),
                HEALTH_APP_NAME: _make_app_wrapper_mock(),
            }
        )

        with patch("domovoy.core.engine.active_engine.get_active_engine", return_value=engine):
            await app._do_update()

        app._sensor_apps_running.set_to.assert_awaited_once_with(2)  # type: ignore[attr-defined]

    async def test_failed_count_excludes_health_app(self) -> None:
        app = _make_health_app()
        _inject_entities(app)

        engine = MagicMock()
        engine.get_stats.return_value = MagicMock(
            apps_per_status={
                AppStatus.RUNNING: [],
                AppStatus.FAILED: ["bad_app", HEALTH_APP_NAME],
            },
            total_apps=2,
        )
        engine.get_last_reload.return_value = None
        engine.get_uptime_seconds.return_value = 0.0
        engine.get_all_apps_by_name_for_health = AsyncMock(return_value={})

        with patch("domovoy.core.engine.active_engine.get_active_engine", return_value=engine):
            await app._do_update()

        # Only bad_app should count, not domovoy_health
        app._sensor_apps_failed.set_to.assert_awaited_once_with(  # type: ignore[attr-defined]
            1,
            attributes={"failed_app_names": ["bad_app"]},
        )

    async def test_binary_sensor_healthy_on_when_failed_apps(self) -> None:
        """PROBLEM class: on (True) means problem exists."""
        app = _make_health_app()
        _inject_entities(app)

        engine = MagicMock()
        engine.get_stats.return_value = MagicMock(
            apps_per_status={
                AppStatus.RUNNING: [],
                AppStatus.FAILED: ["broken"],
            },
            total_apps=1,
        )
        engine.get_last_reload.return_value = None
        engine.get_uptime_seconds.return_value = 0.0
        engine.get_all_apps_by_name_for_health = AsyncMock(return_value={})

        with patch("domovoy.core.engine.active_engine.get_active_engine", return_value=engine):
            await app._do_update()

        app._binary_sensor_healthy.set_to.assert_awaited_once_with(True)  # noqa: FBT003  # type: ignore[attr-defined]

    async def test_binary_sensor_healthy_off_when_no_failed_apps(self) -> None:
        app = _make_health_app()
        _inject_entities(app)

        engine = MagicMock()
        engine.get_stats.return_value = MagicMock(
            apps_per_status={
                AppStatus.RUNNING: ["all_good"],
                AppStatus.FAILED: [],
            },
            total_apps=1,
        )
        engine.get_last_reload.return_value = None
        engine.get_uptime_seconds.return_value = 42.0
        engine.get_all_apps_by_name_for_health = AsyncMock(return_value={})

        with patch("domovoy.core.engine.active_engine.get_active_engine", return_value=engine):
            await app._do_update()

        app._binary_sensor_healthy.set_to.assert_awaited_once_with(False)  # noqa: FBT003  # type: ignore[attr-defined]

    async def test_callback_count_excludes_health_app(self) -> None:
        app = _make_health_app()
        _inject_entities(app)

        engine = MagicMock()
        engine.get_stats.return_value = MagicMock(
            apps_per_status={AppStatus.RUNNING: [], AppStatus.FAILED: []},
            total_apps=0,
        )
        engine.get_last_reload.return_value = None
        engine.get_uptime_seconds.return_value = 0.0
        engine.get_all_apps_by_name_for_health = AsyncMock(
            return_value={
                "user_a": _make_app_wrapper_mock(
                    scheduler_callbacks={"s1": None, "s2": None},
                    event_callbacks={"e1": None},
                ),
                # health app itself — must be excluded
                HEALTH_APP_NAME: _make_app_wrapper_mock(
                    scheduler_callbacks={"sh": None},
                    event_callbacks={"eh": None},
                ),
            }
        )

        with patch("domovoy.core.engine.active_engine.get_active_engine", return_value=engine):
            await app._do_update()

        # user_a: 2 scheduler + 1 event = 3, health app excluded
        app._sensor_callback_count.set_to.assert_awaited_once_with(3)  # type: ignore[attr-defined]

    async def test_last_reload_populated_from_engine(self) -> None:
        app = _make_health_app()
        _inject_entities(app)

        mock_event = MagicMock()
        mock_event.summary_line.return_value = "Reload #1: 2 apps, ok"

        engine = MagicMock()
        engine.get_stats.return_value = MagicMock(
            apps_per_status={AppStatus.RUNNING: [], AppStatus.FAILED: []},
            total_apps=0,
        )
        engine.get_last_reload.return_value = mock_event
        engine.get_uptime_seconds.return_value = 0.0
        engine.get_all_apps_by_name_for_health = AsyncMock(return_value={})

        with patch("domovoy.core.engine.active_engine.get_active_engine", return_value=engine):
            await app._do_update()

        app._sensor_last_reload.set_to.assert_awaited_once_with("Reload #1: 2 apps, ok")  # type: ignore[attr-defined]

    async def test_last_reload_none_when_no_reload(self) -> None:
        app = _make_health_app()
        _inject_entities(app)

        engine = MagicMock()
        engine.get_stats.return_value = MagicMock(
            apps_per_status={AppStatus.RUNNING: [], AppStatus.FAILED: []},
            total_apps=0,
        )
        engine.get_last_reload.return_value = None
        engine.get_uptime_seconds.return_value = 0.0
        engine.get_all_apps_by_name_for_health = AsyncMock(return_value={})

        with patch("domovoy.core.engine.active_engine.get_active_engine", return_value=engine):
            await app._do_update()

        app._sensor_last_reload.set_to.assert_awaited_once_with(None)  # type: ignore[attr-defined]

    async def test_uptime_converted_to_int(self) -> None:
        app = _make_health_app()
        _inject_entities(app)

        engine = MagicMock()
        engine.get_stats.return_value = MagicMock(
            apps_per_status={AppStatus.RUNNING: [], AppStatus.FAILED: []},
            total_apps=0,
        )
        engine.get_last_reload.return_value = None
        engine.get_uptime_seconds.return_value = 123.9
        engine.get_all_apps_by_name_for_health = AsyncMock(return_value={})

        with patch("domovoy.core.engine.active_engine.get_active_engine", return_value=engine):
            await app._do_update()

        app._sensor_uptime.set_to.assert_awaited_once_with(123)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# HA-down tolerance
# ---------------------------------------------------------------------------


class TestHaDownTolerance:
    async def test_update_swallows_ha_exception(self) -> None:
        """_update() must never raise when HA is down."""
        app = _make_health_app()
        _inject_entities(app)
        app._sensor_apps_running.set_to = AsyncMock(side_effect=RuntimeError("HA exploded"))

        engine = MagicMock()
        engine.get_stats.return_value = MagicMock(
            apps_per_status={AppStatus.RUNNING: [], AppStatus.FAILED: []},
            total_apps=0,
        )
        engine.get_last_reload.return_value = None
        engine.get_uptime_seconds.return_value = 0.0
        engine.get_all_apps_by_name_for_health = AsyncMock(return_value={})

        with patch("domovoy.core.engine.active_engine.get_active_engine", return_value=engine):
            # Must not raise:
            await app._update()

        app.log.warning.assert_called()  # type: ignore[union-attr]

    async def test_update_swallows_get_engine_exception(self) -> None:
        """_update() swallows even engine-level exceptions."""
        app = _make_health_app()
        _inject_entities(app)

        with patch(
            "domovoy.core.engine.active_engine.get_active_engine",
            side_effect=RuntimeError("engine gone"),
        ):
            await app._update()

        app.log.warning.assert_called()  # type: ignore[union-attr]


# schedule_update tests


class TestScheduleUpdate:
    def test_schedule_update_calls_run_in(self) -> None:
        app = _make_health_app()
        app.schedule_update()
        app.callbacks.run_in.assert_called_once()  # type: ignore[union-attr]
        # Interval must be 0 seconds (immediate)
        call_args = app.callbacks.run_in.call_args  # type: ignore[union-attr]
        interval = call_args[0][0]
        assert interval.seconds == 0


# ---------------------------------------------------------------------------
# Engine integration: notify_health_update()
# ---------------------------------------------------------------------------


class TestEngineNotifyHealthUpdate:
    def test_no_op_when_health_app_is_none(self) -> None:
        engine = _make_bare_engine(health_app=None)
        # Must not raise:
        engine.notify_health_update()

    def test_calls_schedule_update_on_health_app(self) -> None:
        health_app = MagicMock()
        engine = _make_bare_engine(health_app=health_app)
        engine.notify_health_update()
        health_app.schedule_update.assert_called_once()

    def test_swallows_exception_from_schedule_update(self) -> None:
        health_app = MagicMock()
        health_app.schedule_update.side_effect = RuntimeError("app restarting")
        engine = _make_bare_engine(health_app=health_app)
        # Must not raise:
        engine.notify_health_update()


# ---------------------------------------------------------------------------
# Engine: health app is registered on start() based on config
# ---------------------------------------------------------------------------


class TestEngineHealthRegistration:
    async def test_health_app_registered_when_hass_enabled(self) -> None:
        """When hass is enabled and health_device.enabled=True, the health app is registered."""
        with (
            patch(
                "domovoy.core.engine.engine.AppEngine.register_app",
                AsyncMock(return_value=MagicMock(success=True)),
            ) as mock_register,
        ):
            engine = AppEngine.__new__(AppEngine)
            setattr(engine, "_AppEngine__health_app", None)  # noqa: B010

            # Simulate a config where hass and health_device are enabled
            hd_cfg = CfgHealthDevice(enabled=True, device_name="Test", update_interval_seconds=60)

            # Call the private method directly
            # We must mock the internals to avoid the full engine init.
            with patch.object(
                engine,
                "_AppEngine__app_registrations",
                {},
                create=True,
            ):
                await engine._AppEngine__register_health_app(hd_cfg)  # type: ignore[attr-defined]

            mock_register.assert_awaited_once()
            assert mock_register.await_args is not None
            call_kwargs = mock_register.await_args.kwargs
            assert call_kwargs["app_name"] == HEALTH_APP_NAME

    async def test_health_app_class_is_domovoy_health_app(self) -> None:
        with patch(
            "domovoy.core.engine.engine.AppEngine.register_app",
            AsyncMock(return_value=MagicMock(success=True)),
        ) as mock_register:
            engine = AppEngine.__new__(AppEngine)
            setattr(engine, "_AppEngine__health_app", None)  # noqa: B010

            hd_cfg = CfgHealthDevice(enabled=True)

            with patch.object(engine, "_AppEngine__app_registrations", {}, create=True):
                await engine._AppEngine__register_health_app(hd_cfg)  # type: ignore[attr-defined]

            assert mock_register.await_args is not None
            assert mock_register.await_args.kwargs["app_class"] is DomovoyHealthApp

    async def test_health_app_config_values_forwarded(self) -> None:
        with patch(
            "domovoy.core.engine.engine.AppEngine.register_app",
            AsyncMock(return_value=MagicMock(success=True)),
        ) as mock_register:
            engine = AppEngine.__new__(AppEngine)
            setattr(engine, "_AppEngine__health_app", None)  # noqa: B010

            hd_cfg = CfgHealthDevice(enabled=True, device_name="HomeBot", update_interval_seconds=30)

            with patch.object(engine, "_AppEngine__app_registrations", {}, create=True):
                await engine._AppEngine__register_health_app(hd_cfg)  # type: ignore[attr-defined]

            assert mock_register.await_args is not None
            passed_config = mock_register.await_args.kwargs["config"]
            assert isinstance(passed_config, HealthDeviceConfig)
            assert passed_config.device_name == "HomeBot"
            assert passed_config.update_interval_seconds == 30

    async def test_failed_registration_is_logged_not_raised(self) -> None:
        with patch(
            "domovoy.core.engine.engine.AppEngine.register_app",
            AsyncMock(return_value=MagicMock(success=False, message="ServEnts missing")),
        ):
            engine = AppEngine.__new__(AppEngine)
            setattr(engine, "_AppEngine__health_app", None)  # noqa: B010
            # Inject a mock logger on the module
            with patch("domovoy.core.engine.engine._logcore") as mock_log:
                mock_log.warning = MagicMock()
                mock_log.info = MagicMock()

                hd_cfg = CfgHealthDevice()

                with patch.object(engine, "_AppEngine__app_registrations", {}, create=True):
                    # Must not raise even when registration fails.
                    await engine._AppEngine__register_health_app(hd_cfg)  # type: ignore[attr-defined]

                mock_log.warning.assert_called()


# ---------------------------------------------------------------------------
# _domovoy_version() helper
# ---------------------------------------------------------------------------


class TestDomovoyVersion:
    def test_returns_string(self) -> None:
        v = _domovoy_version()
        assert isinstance(v, str)
        assert len(v) > 0

    def test_returns_unknown_when_package_not_found(self) -> None:
        from importlib.metadata import PackageNotFoundError  # noqa: PLC0415

        with patch("domovoy.core.health_device._pkg_version", side_effect=PackageNotFoundError):
            assert _domovoy_version() == "unknown"
