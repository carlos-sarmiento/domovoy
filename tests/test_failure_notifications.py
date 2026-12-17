"""Tests for App-failure notifications pushed to Home Assistant.

Coverage:
- Notifier sends persistent_notification on app failure during initialize().
- Notifier sends notify.* service when notify_service is configured.
- Notifier fires domovoy_app_failed HA event.
- HA down (not connected) is logged and skipped — never raises.
- HA not configured (hass_core=None) is logged and skipped — never raises.
- Throttling suppresses repeat notifications within the window.
- Throttle resets after the window passes.
- Disabled flag (on_app_failed=False) is fully respected.
- Reload regression triggers notification via record_reload_event.
- Bad notify_service format is logged and skipped.
- call_service and fire_event failures are swallowed with a log warning.
"""

from __future__ import annotations

import asyncio
import datetime
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from domovoy.core.failure_notifications import (
    AppFailureNotifier,
    _parse_aggregation_window,
    _parse_throttle,
    build_notifier_from_config,
)
from domovoy.core.configuration import FailureNotificationsConfig
from domovoy.core.engine.engine import AppEngine
from domovoy.core.reload_history import (
    AppReloadOutcome,
    AppReloadStatus,
    ReloadEvent,
    ReloadOutcome,
    ReloadTrigger,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_hass(*, connected: bool = True) -> MagicMock:
    """Build a minimal HassCore mock."""
    hass = MagicMock()
    hass.is_connected.return_value = connected
    hass.call_service = AsyncMock()
    hass.fire_event = AsyncMock()
    return hass


def _make_notifier(
    *,
    enabled: bool = True,
    persistent: bool = True,
    notify_service: str | None = None,
    throttle_seconds: float = 0,
    aggregation_seconds: float = 0,
) -> AppFailureNotifier:
    return AppFailureNotifier(
        enabled=enabled,
        persistent_notification=persistent,
        notify_service=notify_service,
        throttle=datetime.timedelta(seconds=throttle_seconds),
        aggregation_window=datetime.timedelta(seconds=aggregation_seconds),
    )


def _make_bare_engine_with_notifier(notifier: AppFailureNotifier, hass_core: MagicMock | None) -> AppEngine:
    """Construct a minimal AppEngine with just the notifier and hass_core wired."""
    engine = AppEngine.__new__(AppEngine)
    setattr(engine, "_AppEngine__failure_notifier", notifier)  # noqa: B010
    setattr(engine, "_AppEngine__hass_core", hass_core)  # noqa: B010
    setattr(engine, "_AppEngine__reload_history", MagicMock())  # noqa: B010
    return engine


# ---------------------------------------------------------------------------
# Unit tests for AppFailureNotifier
# ---------------------------------------------------------------------------


class TestNotifierEnabled:
    async def test_sends_persistent_notification_when_connected(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier()

        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="heating",
            app_name_for_logs="HeatingApp.heating",
            phase="initialize",
            error_summary="RuntimeError: boom",
        )

        hass.call_service.assert_awaited_once()
        call_kwargs = hass.call_service.await_args.kwargs
        assert call_kwargs["domain"] == "persistent_notification"
        assert call_kwargs["service"] == "create"
        assert call_kwargs["service_data"]["title"] == "Domovoy: 1 app failure"
        assert "RuntimeError: boom" in call_kwargs["service_data"]["message"]
        assert call_kwargs["service_data"]["notification_id"] == "domovoy_app_failures"

    async def test_fires_domovoy_app_failed_event(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier()

        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="heating",
            app_name_for_logs="HeatingApp.heating",
            phase="initialize",
            error_summary="RuntimeError: boom",
        )

        hass.fire_event.assert_awaited_once()
        event_type, event_data = hass.fire_event.await_args.args
        assert event_type == "domovoy_app_failed"
        assert event_data["app_name"] == "heating"
        assert event_data["phase"] == "initialize"
        assert event_data["error_summary"] == "RuntimeError: boom"
        assert "timestamp" in event_data

    async def test_sends_notify_service_when_configured(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(notify_service="notify.mobile_app_pixel")

        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="lighting",
            app_name_for_logs="LightApp.lighting",
            phase="initialize",
            error_summary="ImportError: x",
        )

        # Two call_service calls: persistent_notification and notify
        assert hass.call_service.await_count == 2
        notify_call = hass.call_service.await_args_list[1]
        assert notify_call.kwargs["domain"] == "notify"
        assert notify_call.kwargs["service"] == "mobile_app_pixel"

    async def test_no_notify_service_call_when_not_configured(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(notify_service=None)

        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="app1",
            app_name_for_logs="App.app1",
            phase="initialize",
            error_summary=None,
        )

        # Only the persistent_notification call — no notify service call.
        assert hass.call_service.await_count == 1
        assert hass.call_service.await_args.kwargs["domain"] == "persistent_notification"

    async def test_no_persistent_notification_when_disabled(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(persistent=False)

        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="app1",
            app_name_for_logs="App.app1",
            phase="initialize",
            error_summary="err",
        )

        # Only the fire_event call; no call_service calls.
        hass.call_service.assert_not_awaited()
        hass.fire_event.assert_awaited_once()

    async def test_message_contains_phase_and_timestamp(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier()
        ts = datetime.datetime(2026, 7, 2, 12, 0, 0, tzinfo=datetime.UTC)

        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="sensor_app",
            app_name_for_logs="SensorApp.sensor_app",
            phase="reload",
            error_summary=None,
            timestamp=ts,
        )

        service_data = hass.call_service.await_args.kwargs["service_data"]
        assert "reload" in service_data["message"]
        assert "2026-07-02" in service_data["message"]


class TestNotifierDisabled:
    async def test_disabled_suppresses_all_calls(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(enabled=False)

        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="app",
            app_name_for_logs="App.app",
            phase="initialize",
            error_summary="err",
        )

        hass.call_service.assert_not_awaited()
        hass.fire_event.assert_not_awaited()


class TestNotificationAggregation:
    async def test_seventy_rapid_failures_send_one_bounded_persistent_notification(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(aggregation_seconds=60)
        now = datetime.datetime(2026, 8, 9, 12, 0, tzinfo=datetime.UTC)

        for index in range(70):
            await notifier.notify_app_failed(
                hass_core=hass,
                app_name=f"app_{index:02d}",
                app_name_for_logs=f"App.app_{index:02d}",
                phase="initialize",
                error_summary=f"RuntimeError: failure {index}",
                timestamp=now + datetime.timedelta(milliseconds=index),
            )

        hass.call_service.assert_not_awaited()
        assert hass.fire_event.await_count == 70

        await notifier.flush_pending()

        hass.call_service.assert_awaited_once()
        service_data = hass.call_service.await_args.kwargs["service_data"]
        assert service_data["notification_id"] == "domovoy_app_failures"
        assert service_data["title"] == "Domovoy: 70 app failures"
        assert "70 app failure(s)" in service_data["message"]
        assert "app_00" in service_data["message"]
        assert "app_09" in service_data["message"]
        assert "app_10" not in service_data["message"]
        assert "60 more failure(s)" in service_data["message"]

    async def test_mobile_notify_service_is_called_once_for_burst(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(
            notify_service="notify.mobile_app_pixel",
            aggregation_seconds=60,
        )

        for app_name in ("heating", "lighting", "security"):
            await notifier.notify_app_failed(
                hass_core=hass,
                app_name=app_name,
                app_name_for_logs=f"App.{app_name}",
                phase="initialize",
                error_summary="RuntimeError: boom",
            )

        await notifier.flush_pending()

        assert hass.call_service.await_count == 2
        persistent_call, notify_call = hass.call_service.await_args_list
        assert persistent_call.kwargs["domain"] == "persistent_notification"
        assert notify_call.kwargs["domain"] == "notify"
        assert notify_call.kwargs["service"] == "mobile_app_pixel"

    async def test_later_failure_episode_creates_new_aggregate_update(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(aggregation_seconds=60)

        for app_name in ("first", "second"):
            await notifier.notify_app_failed(
                hass_core=hass,
                app_name=app_name,
                app_name_for_logs=f"App.{app_name}",
                phase="initialize",
                error_summary="first episode",
            )
        await notifier.flush_pending()

        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="later",
            app_name_for_logs="App.later",
            phase="initialize",
            error_summary="second episode",
        )
        await notifier.flush_pending()

        assert hass.call_service.await_count == 2
        first_data = hass.call_service.await_args_list[0].kwargs["service_data"]
        second_data = hass.call_service.await_args_list[1].kwargs["service_data"]
        assert first_data["notification_id"] == second_data["notification_id"] == "domovoy_app_failures"
        assert first_data["title"] == "Domovoy: 2 app failures"
        assert second_data["title"] == "Domovoy: 1 app failure"
        assert "later" in second_data["message"]

    async def test_isolated_failure_flushes_after_quiet_window(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(aggregation_seconds=0.01)

        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="isolated",
            app_name_for_logs="App.isolated",
            phase="initialize",
            error_summary="RuntimeError: alone",
        )

        flush_task = notifier._flush_task
        assert flush_task is not None
        await asyncio.wait_for(flush_task, timeout=1)

        hass.call_service.assert_awaited_once()
        assert notifier._flush_task is None

    async def test_new_failure_resets_quiet_window_deadline(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(aggregation_seconds=60)

        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="first",
            app_name_for_logs="App.first",
            phase="initialize",
            error_summary="first",
        )
        first_deadline = notifier._flush_deadline
        await asyncio.sleep(0)
        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="second",
            app_name_for_logs="App.second",
            phase="initialize",
            error_summary="second",
        )

        assert first_deadline is not None
        assert notifier._flush_deadline is not None
        assert notifier._flush_deadline > first_deadline
        await notifier.flush_pending()

    async def test_engine_shutdown_flushes_and_cancels_pending_task(self) -> None:
        hass = _make_hass(connected=True)
        hass.stop = AsyncMock()
        notifier = _make_notifier(aggregation_seconds=60)
        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="startup_failure",
            app_name_for_logs="App.startup_failure",
            phase="initialize",
            error_summary="RuntimeError: boom",
        )
        pending_task = notifier._flush_task
        assert pending_task is not None

        engine = AppEngine.__new__(AppEngine)
        setattr(engine, "_AppEngine__health_app", None)  # noqa: B010
        setattr(engine, "_error_digest_task", None)  # noqa: B010
        setattr(engine, "_AppEngine__shell_server", None)  # noqa: B010
        setattr(engine, "_AppEngine__watchdog", MagicMock(stop=AsyncMock()))  # noqa: B010
        setattr(engine, "_AppEngine__secrets_watcher", None)  # noqa: B010
        setattr(engine, "_AppEngine__failure_notifier", notifier)  # noqa: B010
        setattr(engine, "_AppEngine__webapi", None)  # noqa: B010
        setattr(engine, "_AppEngine__callback_register", MagicMock())  # noqa: B010
        setattr(engine, "_AppEngine__event_listener", MagicMock())  # noqa: B010
        setattr(engine, "_AppEngine__hass_core", hass)  # noqa: B010
        setattr(engine, "_AppEngine__mqtt_core", None)  # noqa: B010
        setattr(engine, "_AppEngine__http_core", MagicMock(stop=AsyncMock()))  # noqa: B010
        setattr(engine, "_AppEngine__history_persistence", None)  # noqa: B010
        setattr(engine, "_AppEngine__storage_core", MagicMock(stop=AsyncMock()))  # noqa: B010

        with patch.object(engine, "terminate_all_apps_before_engine_stop", AsyncMock()):
            await engine.stop()

        hass.call_service.assert_awaited_once()
        hass.stop.assert_awaited_once()
        assert pending_task.cancelled()
        assert notifier._flush_task is None


class TestHassDown:
    async def test_ha_disconnected_logs_and_skips(self) -> None:
        hass = _make_hass(connected=False)
        notifier = _make_notifier()

        # Must not raise.
        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="app",
            app_name_for_logs="App.app",
            phase="initialize",
            error_summary="err",
        )

        hass.call_service.assert_not_awaited()
        hass.fire_event.assert_not_awaited()

    async def test_ha_none_logs_and_skips(self) -> None:
        notifier = _make_notifier()

        # Must not raise even with no HA at all.
        await notifier.notify_app_failed(
            hass_core=None,
            app_name="app",
            app_name_for_logs="App.app",
            phase="initialize",
            error_summary="err",
        )

    async def test_call_service_failure_is_swallowed(self) -> None:
        hass = _make_hass(connected=True)
        hass.call_service = AsyncMock(side_effect=RuntimeError("HA is down"))
        notifier = _make_notifier()

        # Must not raise.
        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="app",
            app_name_for_logs="App.app",
            phase="initialize",
            error_summary="err",
        )

    async def test_fire_event_failure_is_swallowed(self) -> None:
        hass = _make_hass(connected=True)
        hass.fire_event = AsyncMock(side_effect=RuntimeError("fire failed"))
        notifier = _make_notifier()

        # Must not raise.
        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="app",
            app_name_for_logs="App.app",
            phase="initialize",
            error_summary="err",
        )

    async def test_bad_notify_service_format_is_skipped(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(notify_service="notify_no_dot")

        # Must not raise.
        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="app",
            app_name_for_logs="App.app",
            phase="initialize",
            error_summary="err",
        )

        # Only the persistent_notification call — bad service skipped.
        assert hass.call_service.await_count == 1
        assert hass.call_service.await_args.kwargs["domain"] == "persistent_notification"


class TestThrottling:
    async def test_throttle_suppresses_repeat_within_window(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(throttle_seconds=60)
        now = datetime.datetime.now(tz=datetime.UTC)

        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="app",
            app_name_for_logs="App.app",
            phase="initialize",
            error_summary="err",
            timestamp=now,
        )
        # Second call within the throttle window.
        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="app",
            app_name_for_logs="App.app",
            phase="initialize",
            error_summary="err",
            timestamp=now + datetime.timedelta(seconds=30),
        )

        # Only one notification sent.
        assert hass.call_service.await_count == 1

    async def test_throttle_does_not_suppress_after_window(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(throttle_seconds=60)
        now = datetime.datetime.now(tz=datetime.UTC)

        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="app",
            app_name_for_logs="App.app",
            phase="initialize",
            error_summary="err",
            timestamp=now,
        )
        # Second call outside the throttle window.
        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="app",
            app_name_for_logs="App.app",
            phase="initialize",
            error_summary="err",
            timestamp=now + datetime.timedelta(seconds=120),
        )

        # Two notifications sent.
        assert hass.call_service.await_count == 2

    async def test_throttle_keyed_by_app_and_phase(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(throttle_seconds=600)
        now = datetime.datetime.now(tz=datetime.UTC)

        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="app",
            app_name_for_logs="App.app",
            phase="initialize",
            error_summary="err",
            timestamp=now,
        )
        # Different phase — must NOT be throttled.
        await notifier.notify_app_failed(
            hass_core=hass,
            app_name="app",
            app_name_for_logs="App.app",
            phase="reload",
            error_summary="err",
            timestamp=now + datetime.timedelta(seconds=1),
        )

        # Two notifications sent (one per phase).
        assert hass.call_service.await_count == 2

    async def test_throttle_zero_means_always_notify(self) -> None:
        hass = _make_hass(connected=True)
        notifier = _make_notifier(throttle_seconds=0)
        now = datetime.datetime.now(tz=datetime.UTC)

        for _ in range(3):
            await notifier.notify_app_failed(
                hass_core=hass,
                app_name="app",
                app_name_for_logs="App.app",
                phase="initialize",
                error_summary="err",
                timestamp=now,
            )

        assert hass.call_service.await_count == 3


# ---------------------------------------------------------------------------
# build_notifier_from_config
# ---------------------------------------------------------------------------


class TestBuildFromConfig:
    def test_defaults(self) -> None:
        config = FailureNotificationsConfig()
        notifier = build_notifier_from_config(config)
        assert notifier.enabled is True
        assert notifier.persistent_notification is True
        assert notifier.notify_service is None
        assert notifier.throttle == datetime.timedelta(minutes=15)
        assert notifier.aggregation_window == datetime.timedelta(seconds=2)

    def test_disabled(self) -> None:
        config = FailureNotificationsConfig(on_app_failed=False)
        notifier = build_notifier_from_config(config)
        assert notifier.enabled is False

    def test_notify_service_set(self) -> None:
        config = FailureNotificationsConfig(notify_service="notify.mobile_app_phone")
        notifier = build_notifier_from_config(config)
        assert notifier.notify_service == "notify.mobile_app_phone"

    def test_custom_throttle(self) -> None:
        config = FailureNotificationsConfig(throttle="30m")
        notifier = build_notifier_from_config(config)
        assert notifier.throttle == datetime.timedelta(minutes=30)

    def test_custom_aggregation_window(self) -> None:
        config = FailureNotificationsConfig(aggregation_window="5s")
        notifier = build_notifier_from_config(config)
        assert notifier.aggregation_window == datetime.timedelta(seconds=5)


class TestParseThrottle:
    def test_minutes(self) -> None:
        assert _parse_throttle("15m") == datetime.timedelta(minutes=15)

    def test_hours(self) -> None:
        assert _parse_throttle("1h") == datetime.timedelta(hours=1)

    def test_seconds(self) -> None:
        assert _parse_throttle("90s") == datetime.timedelta(seconds=90)

    def test_invalid_falls_back_to_15m(self) -> None:
        result = _parse_throttle("not-a-time")
        assert result == datetime.timedelta(minutes=15)


class TestParseAggregationWindow:
    def test_seconds(self) -> None:
        assert _parse_aggregation_window("3s") == datetime.timedelta(seconds=3)

    def test_invalid_falls_back_to_two_seconds(self) -> None:
        assert _parse_aggregation_window("not-a-time") == datetime.timedelta(seconds=2)


# ---------------------------------------------------------------------------
# Engine-level: __start_app_unlocked fires notification
# ---------------------------------------------------------------------------


class TestEngineStartupFailureNotification:
    async def test_startup_failure_sends_notification(self) -> None:
        """When initialize() raises, the engine should push a notification.

        We inject a pre-built wrapper so the test doesn't need a full AppEngine
        with http_core / storage_core / etc. This mirrors the pattern used in
        test_servent_availability.py (TestEngineLifecycleHook).
        """
        from domovoy.core.app_infra import AppStatus, AppWrapper, EmptyAppConfig
        from domovoy.core.engine.engine import AppEngine, AppRegistration
        from domovoy.applications import AppBase

        class BoomApp(AppBase[EmptyAppConfig]):
            async def initialize(self) -> None:
                raise RuntimeError("boom at startup")

        notifier = AppFailureNotifier(
            enabled=True,
            persistent_notification=True,
            notify_service=None,
            throttle=datetime.timedelta(seconds=0),
        )
        notifier.notify_app_failed = AsyncMock()

        hass = _make_hass(connected=True)

        engine = AppEngine.__new__(AppEngine)
        setattr(engine, "_AppEngine__failure_notifier", notifier)  # noqa: B010
        setattr(engine, "_AppEngine__hass_core", hass)  # noqa: B010
        setattr(engine, "_AppEngine__callback_register", MagicMock())  # noqa: B010
        setattr(engine, "_AppEngine__secrets_vault", None)  # noqa: B010
        setattr(engine, "_AppEngine__app_registrations", {})  # noqa: B010
        setattr(engine, "_AppEngine__app_locks", {})  # noqa: B010

        # Build a minimal wrapper that will raise on initialize().
        wrapper = AppWrapper(
            config=EmptyAppConfig(),
            app_name="boom_app",
            filepath="/fake/boom_apps.py",
            module_name="fake",
            class_name="BoomApp",
            status=AppStatus.CREATED,
            logging_config_name="test",
            app_name_for_logs="BoomApp.boom_app",
        )
        app = object.__new__(BoomApp)
        wrapper.app = app

        app_registration = AppRegistration(
            app_class=BoomApp,
            app_name="boom_app",
            app_path="/fake/boom_apps.py",
            config=EmptyAppConfig(),
            logging_config_name="test",
            active_instance=wrapper,
        )
        engine._AppEngine__app_registrations["boom_app"] = app_registration  # type: ignore[attr-defined]

        # Patch __build_app_instance to return our pre-built wrapper (so we skip
        # the real plugin wiring) and __terminate_app_unlocked to be a no-op.
        with (
            patch.object(engine, "_AppEngine__build_app_instance", return_value=wrapper),  # type: ignore[attr-defined]
            patch.object(engine, "_AppEngine__terminate_app_unlocked", AsyncMock()),  # type: ignore[attr-defined]
        ):
            await engine._AppEngine__start_app_unlocked(app_registration)  # type: ignore[attr-defined]

        notifier.notify_app_failed.assert_awaited_once()
        assert notifier.notify_app_failed.await_args is not None
        kwargs = notifier.notify_app_failed.await_args.kwargs
        assert kwargs["app_name"] == "boom_app"
        assert kwargs["phase"] == "initialize"
        assert "RuntimeError" in kwargs["error_summary"]


# ---------------------------------------------------------------------------
# Engine-level: record_reload_event fires notification for regressions
# ---------------------------------------------------------------------------


class TestEngineReloadRegressionNotification:
    def _make_regressed_event(self, app_name: str) -> ReloadEvent:
        return ReloadEvent(
            reload_id=1,
            timestamp=datetime.datetime.now(tz=datetime.UTC),
            trigger=ReloadTrigger.FILE_CHANGE,
            trigger_files=["/apps/foo_apps.py"],
            app_outcomes=[
                AppReloadOutcome(
                    app_name=app_name,
                    status=AppReloadStatus.FAILED,
                    status_before=str(AppReloadStatus.RUNNING),
                    first_error_line="ImportError: missing module",
                )
            ],
            outcome=ReloadOutcome.PARTIAL,
        )

    async def test_reload_regression_queues_notification(self) -> None:
        """record_reload_event fires a background notification for regressed apps."""
        notifier = AppFailureNotifier(
            enabled=True,
            persistent_notification=True,
            notify_service=None,
            throttle=datetime.timedelta(seconds=0),
        )
        notifier.notify_app_failed = AsyncMock()

        hass = _make_hass(connected=True)

        engine = AppEngine.__new__(AppEngine)
        setattr(engine, "_AppEngine__failure_notifier", notifier)  # noqa: B010
        setattr(engine, "_AppEngine__hass_core", hass)  # noqa: B010

        # Minimal reload_history mock.
        history = MagicMock()
        setattr(engine, "_AppEngine__reload_history", history)  # noqa: B010

        event = self._make_regressed_event("heating_app")

        # Patch get_main_config so notify_on_regression=True
        cfg = MagicMock()
        cfg.reload_history.notify_on_regression = True

        with (
            patch("domovoy.core.engine.engine.get_main_config", return_value=cfg),
            patch("domovoy.core.engine.engine.run_and_forget_task") as mock_forget,
        ):
            engine.record_reload_event(event)  # type: ignore[attr-defined]

        # run_and_forget_task should have been called with a coroutine.
        mock_forget.assert_called_once()
        queued_coro = mock_forget.call_args.args[0]
        queued_coro.close()
        task_name = (
            mock_forget.call_args.kwargs.get("name") or mock_forget.call_args.args[1]
            if len(mock_forget.call_args.args) > 1
            else None
        )
        assert task_name is None or "heating_app" in task_name

    async def test_no_notification_when_no_regression(self) -> None:
        """record_reload_event must NOT push notifications for non-regressed events."""
        notifier = AppFailureNotifier(
            enabled=True,
            persistent_notification=True,
            notify_service=None,
            throttle=datetime.timedelta(seconds=0),
        )
        notifier.notify_app_failed = AsyncMock()

        engine = AppEngine.__new__(AppEngine)
        setattr(engine, "_AppEngine__failure_notifier", notifier)  # noqa: B010
        setattr(engine, "_AppEngine__hass_core", _make_hass())  # noqa: B010

        history = MagicMock()
        setattr(engine, "_AppEngine__reload_history", history)  # noqa: B010

        # A fully successful reload — no regressions.
        event = ReloadEvent(
            reload_id=2,
            timestamp=datetime.datetime.now(tz=datetime.UTC),
            trigger=ReloadTrigger.FILE_CHANGE,
            trigger_files=["/apps/foo_apps.py"],
            app_outcomes=[
                AppReloadOutcome(
                    app_name="ok_app",
                    status=AppReloadStatus.RUNNING,
                    status_before=str(AppReloadStatus.RUNNING),
                )
            ],
            outcome=ReloadOutcome.OK,
        )

        cfg = MagicMock()
        cfg.reload_history.notify_on_regression = True

        with (
            patch("domovoy.core.engine.engine.get_main_config", return_value=cfg),
            patch("domovoy.core.engine.engine.run_and_forget_task") as mock_forget,
        ):
            engine.record_reload_event(event)  # type: ignore[attr-defined]

        mock_forget.assert_not_called()

    async def test_no_notification_when_notify_on_regression_false(self) -> None:
        notifier = AppFailureNotifier(
            enabled=True,
            persistent_notification=True,
            notify_service=None,
            throttle=datetime.timedelta(seconds=0),
        )

        engine = AppEngine.__new__(AppEngine)
        setattr(engine, "_AppEngine__failure_notifier", notifier)  # noqa: B010
        setattr(engine, "_AppEngine__hass_core", _make_hass())  # noqa: B010

        history = MagicMock()
        setattr(engine, "_AppEngine__reload_history", history)  # noqa: B010

        event = self._make_regressed_event("heating_app")

        cfg = MagicMock()
        cfg.reload_history.notify_on_regression = False  # disabled

        with (
            patch("domovoy.core.engine.engine.get_main_config", return_value=cfg),
            patch("domovoy.core.engine.engine.run_and_forget_task") as mock_forget,
        ):
            engine.record_reload_event(event)  # type: ignore[attr-defined]

        mock_forget.assert_not_called()


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


class TestConfigValidation:
    def test_valid_config_passes(self) -> None:
        FailureNotificationsConfig(throttle="15m", aggregation_window="2s").validate()

    def test_invalid_throttle_raises(self) -> None:
        with pytest.raises(ValueError, match="throttle"):
            FailureNotificationsConfig(throttle="not-valid!!!").validate()

    def test_zero_throttle_is_valid(self) -> None:
        FailureNotificationsConfig(throttle="0s").validate()

    def test_invalid_aggregation_window_raises(self) -> None:
        with pytest.raises(ValueError, match="aggregation_window"):
            FailureNotificationsConfig(aggregation_window="not-valid!!!").validate()

    def test_zero_aggregation_window_is_valid(self) -> None:
        FailureNotificationsConfig(aggregation_window="0s").validate()
