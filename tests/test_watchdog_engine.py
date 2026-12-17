"""Engine <-> watchdog wiring.

These tests exercise the seams where the engine hands control to the watchdog,
without spinning a full engine (which needs HA/webapi/storage services). A bare
engine gets a mock ``WatchdogSupervisor`` injected so we can assert the engine
calls the right hook at the right lifecycle point:

- ``restart_app`` / ``__reload_app`` -> ``on_manual_restart`` (backoff reset).
- ``record_reload_event`` -> ``on_reload_event(touched, failed)`` (reload interplay).
- ``stop`` -> ``watchdog.stop`` (cancel pending retries on shutdown).
- helper methods: ``__is_app_running``, ``__app_opted_out_of_watchdog``,
  ``__notify_watchdog_exhausted``.
- opt-out threads from ``register_app`` -> ``AppRegistration.watchdog``.
"""

from __future__ import annotations

import datetime
from unittest.mock import AsyncMock, MagicMock

from domovoy.applications import AppBase, EmptyAppConfig
from domovoy.core.app_infra import AppStatus
from domovoy.core.engine.engine import AppEngine, AppRegistration
from domovoy.core.reload_history import (
    AppReloadOutcome,
    AppReloadStatus,
    ReloadEvent,
    ReloadOutcome,
    ReloadTrigger,
)


class FakeApp(AppBase[EmptyAppConfig]):
    """Minimal concrete AppBase for building AppRegistration test doubles."""


def _make_registration(app_name: str, *, status: AppStatus | None, watchdog: bool = True) -> AppRegistration:
    reg = AppRegistration.__new__(AppRegistration)
    reg.app_class = FakeApp
    reg.app_name = app_name
    reg.app_path = "/x_apps.py"
    reg.config = MagicMock()
    reg.logging_config_name = "test"
    reg.watchdog = watchdog
    if status is None:
        reg.active_instance = None
    else:
        wrapper = MagicMock()
        wrapper.status = status
        reg.active_instance = wrapper
    return reg


def _bare_engine_with_watchdog() -> tuple[AppEngine, MagicMock]:
    engine = AppEngine.__new__(AppEngine)
    watchdog = MagicMock()
    watchdog.on_manual_restart = MagicMock()
    watchdog.on_reload_event = MagicMock()
    watchdog.on_app_failed = MagicMock()
    watchdog.stop = AsyncMock()
    watchdog.get_history = MagicMock(return_value=[])
    watchdog.get_state = MagicMock(return_value=None)
    setattr(engine, "_AppEngine__watchdog", watchdog)  # noqa: B010
    setattr(engine, "_AppEngine__app_registrations", {})  # noqa: B010
    setattr(engine, "_AppEngine__app_locks", {})  # noqa: B010
    return engine, watchdog


# ---------------------------------------------------------------------------
# __reload_app resets watchdog backoff (covers restart_app / meta.restart_app)
# ---------------------------------------------------------------------------


async def test_reload_app_calls_on_manual_restart(monkeypatch) -> None:
    engine, watchdog = _bare_engine_with_watchdog()
    reg = _make_registration("app", status=AppStatus.RUNNING)

    # Stub terminate/start so __reload_app runs without real app machinery.
    monkeypatch.setattr(engine, "_AppEngine__terminate_app_unlocked", AsyncMock())
    monkeypatch.setattr(engine, "_AppEngine__start_app_unlocked", AsyncMock())

    await AppEngine._AppEngine__reload_app(engine, reg)  # type: ignore[attr-defined]

    watchdog.on_manual_restart.assert_called_once_with("app")


async def test_restart_app_routes_through_manual_reset(monkeypatch) -> None:
    engine, watchdog = _bare_engine_with_watchdog()
    reg = _make_registration("app", status=AppStatus.RUNNING)
    engine._AppEngine__app_registrations["app"] = reg  # type: ignore[attr-defined]

    reload_mock = AsyncMock()
    monkeypatch.setattr(engine, "_AppEngine__reload_app", reload_mock)

    result = await engine.restart_app("app")

    # __reload_app is where on_manual_restart lives; restart_app delegates to it.
    reload_mock.assert_awaited_once()
    assert result.success is True


# ---------------------------------------------------------------------------
# record_reload_event -> on_reload_event(touched, failed)
# ---------------------------------------------------------------------------


def _make_reload_event(*, failed_app: str | None) -> ReloadEvent:
    outcomes = [
        AppReloadOutcome(app_name="ok_app", status=AppReloadStatus.RUNNING, status_before="running"),
    ]
    if failed_app is not None:
        outcomes.append(
            AppReloadOutcome(
                app_name=failed_app,
                status=AppReloadStatus.FAILED,
                status_before="running",
                first_error_line="boom",
            ),
        )
    return ReloadEvent(
        reload_id=1,
        timestamp=datetime.datetime.now(tz=datetime.UTC),
        trigger=ReloadTrigger.FILE_CHANGE,
        trigger_files=["/x_apps.py"],
        apps_terminated=["ok_app"] + ([failed_app] if failed_app else []),
        app_outcomes=outcomes,
        outcome=ReloadOutcome.PARTIAL if failed_app else ReloadOutcome.OK,
    )


def _wire_reload_event_deps(engine: AppEngine) -> None:
    from collections import deque  # noqa: PLC0415

    from domovoy.core.reload_history import ReloadHistory  # noqa: PLC0415

    setattr(engine, "_AppEngine__reload_history", ReloadHistory(maxlen=10, records=deque()))  # noqa: B010
    # notify_health_update reads __health_app via getattr default; leave unset.
    setattr(engine, "_AppEngine__health_app", None)  # noqa: B010
    setattr(engine, "_AppEngine__failure_notifier", MagicMock())  # noqa: B010


def test_record_reload_event_passes_touched_and_failed(monkeypatch) -> None:
    engine, watchdog = _bare_engine_with_watchdog()
    _wire_reload_event_deps(engine)

    # notify_on_regression=False so we don't need the notifier machinery here.
    fake_config = MagicMock()
    fake_config.reload_history.notify_on_regression = False
    monkeypatch.setattr("domovoy.core.engine.engine.get_main_config", lambda: fake_config)

    event = _make_reload_event(failed_app="bad_app")
    engine.record_reload_event(event)

    watchdog.on_reload_event.assert_called_once()
    touched, failed = watchdog.on_reload_event.call_args.args
    assert set(touched) == {"ok_app", "bad_app"}
    assert failed == ["bad_app"]


def test_record_reload_event_no_failures(monkeypatch) -> None:
    engine, watchdog = _bare_engine_with_watchdog()
    _wire_reload_event_deps(engine)
    fake_config = MagicMock()
    fake_config.reload_history.notify_on_regression = False
    monkeypatch.setattr("domovoy.core.engine.engine.get_main_config", lambda: fake_config)

    event = _make_reload_event(failed_app=None)
    engine.record_reload_event(event)

    _, failed = watchdog.on_reload_event.call_args.args
    assert failed == []


# ---------------------------------------------------------------------------
# stop cancels pending watchdog retries
# ---------------------------------------------------------------------------


async def test_stop_stops_watchdog(monkeypatch) -> None:
    engine, watchdog = _bare_engine_with_watchdog()
    # Minimal fields stop() touches before the watchdog stop.
    setattr(engine, "_AppEngine__health_app", None)  # noqa: B010
    setattr(engine, "_AppEngine__secrets_watcher", None)  # noqa: B010
    setattr(engine, "_AppEngine__webapi", None)  # noqa: B010
    setattr(engine, "_AppEngine__hass_core", None)  # noqa: B010
    setattr(engine, "_AppEngine__callback_register", MagicMock())  # noqa: B010
    setattr(engine, "_AppEngine__event_listener", MagicMock())  # noqa: B010
    setattr(engine, "_AppEngine__http_core", MagicMock(stop=AsyncMock()))  # noqa: B010
    setattr(engine, "_AppEngine__storage_core", MagicMock(stop=AsyncMock()))  # noqa: B010
    monkeypatch.setattr(engine, "terminate_all_apps_before_engine_stop", AsyncMock())

    await engine.stop()

    watchdog.stop.assert_awaited_once()


# ---------------------------------------------------------------------------
# helper methods
# ---------------------------------------------------------------------------


def test_is_app_running_helper() -> None:
    engine, _ = _bare_engine_with_watchdog()
    engine._AppEngine__app_registrations["run"] = _make_registration("run", status=AppStatus.RUNNING)  # type: ignore[attr-defined]
    engine._AppEngine__app_registrations["fail"] = _make_registration("fail", status=AppStatus.FAILED)  # type: ignore[attr-defined]
    engine._AppEngine__app_registrations["dead"] = _make_registration("dead", status=None)  # type: ignore[attr-defined]

    is_running = engine._AppEngine__is_app_running  # type: ignore[attr-defined]
    assert is_running("run") is True
    assert is_running("fail") is False
    assert is_running("dead") is False
    assert is_running("unknown") is False


def test_opted_out_helper() -> None:
    engine, _ = _bare_engine_with_watchdog()
    engine._AppEngine__app_registrations["on"] = _make_registration("on", status=AppStatus.RUNNING, watchdog=True)  # type: ignore[attr-defined]
    engine._AppEngine__app_registrations["off"] = _make_registration("off", status=AppStatus.RUNNING, watchdog=False)  # type: ignore[attr-defined]

    opted_out = engine._AppEngine__app_opted_out_of_watchdog  # type: ignore[attr-defined]
    assert opted_out("on") is False
    assert opted_out("off") is True
    # The internal health app is always excluded.
    assert opted_out("domovoy_health") is True
    # Unknown apps are not opted out (default to eligible).
    assert opted_out("unknown") is False


async def test_notify_watchdog_exhausted_calls_notifier() -> None:
    engine, _ = _bare_engine_with_watchdog()
    notifier = MagicMock()
    notifier.notify_app_failed = AsyncMock()
    setattr(engine, "_AppEngine__failure_notifier", notifier)  # noqa: B010
    setattr(engine, "_AppEngine__hass_core", None)  # noqa: B010
    engine._AppEngine__app_registrations["app"] = _make_registration("app", status=AppStatus.FAILED)  # type: ignore[attr-defined]

    await engine._AppEngine__notify_watchdog_exhausted("app", "boom")  # type: ignore[attr-defined]

    notifier.notify_app_failed.assert_awaited_once()
    kwargs = notifier.notify_app_failed.call_args.kwargs
    assert kwargs["phase"] == "watchdog"
    assert kwargs["app_name"] == "app"
    assert kwargs["error_summary"] == "boom"


# ---------------------------------------------------------------------------
# opt-out threads register_app -> AppRegistration.watchdog
# ---------------------------------------------------------------------------


def test_app_registration_watchdog_defaults_true() -> None:
    reg = AppRegistration(
        app_class=FakeApp,
        app_name="a",
        app_path="/a_apps.py",
        config=MagicMock(),
        logging_config_name="test",
        active_instance=None,
    )
    assert reg.watchdog is True


def test_app_registration_watchdog_opt_out() -> None:
    reg = AppRegistration(
        app_class=FakeApp,
        app_name="a",
        app_path="/a_apps.py",
        config=MagicMock(),
        logging_config_name="test",
        active_instance=None,
        watchdog=False,
    )
    assert reg.watchdog is False
