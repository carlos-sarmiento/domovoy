from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from domovoy.applications import AppBase, EmptyAppConfig
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.context import context_logger
from domovoy.core.engine.engine import AppEngine, AppRegistration
from domovoy.core.errors import DomovoyError
from domovoy.plugins.plugins import AppPlugin

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_bare_engine() -> AppEngine:
    """Construct an AppEngine without running __init__ (no config / network)."""
    engine = AppEngine.__new__(AppEngine)
    setattr(engine, "_AppEngine__apps_by_path", {})  # noqa: B010
    setattr(engine, "_AppEngine__app_registrations", {})  # noqa: B010
    setattr(engine, "_AppEngine__app_locks", {})  # noqa: B010
    setattr(engine, "_AppEngine__callback_register", MagicMock())  # noqa: B010
    setattr(engine, "_AppEngine__secrets_vault", None)  # noqa: B010
    return engine


def _make_wrapper(app: AppBase, *, status: AppStatus = AppStatus.CREATED) -> AppWrapper:
    wrapper = AppWrapper(
        config=EmptyAppConfig(),
        app_name="app",
        filepath="/x.py",
        module_name="m",
        class_name=type(app).__name__,
        status=status,
        logging_config_name="test",
        app_name_for_logs=f"{type(app).__name__}.app",
    )
    wrapper.app = app
    return wrapper


# ---------------------------------------------------------------------------
# Engine must not call the base initialize() chain a second time.
# ---------------------------------------------------------------------------


async def test_initialize_app_runs_mixin_chain_exactly_once() -> None:
    """The documented mixin pattern calls super().initialize() itself.

    If the engine also walks the base chain, mixin init runs twice. This test
    proves each initialize() in the chain runs exactly once.
    """
    calls: list[str] = []

    class MixinBase(AppBase[EmptyAppConfig]):
        async def initialize(self) -> None:
            await super().initialize()  # chains into AppBase -> AppBaseWithoutConfig
            calls.append("mixin")

    class MyApp(MixinBase):
        async def initialize(self) -> None:
            await super().initialize()
            calls.append("app")

    app = object.__new__(MyApp)
    wrapper = _make_wrapper(app)

    engine = _make_bare_engine()
    await AppEngine._AppEngine__initialize_app(engine, wrapper)  # type: ignore[attr-defined]

    assert calls == ["mixin", "app"]
    assert wrapper.status == AppStatus.RUNNING


async def test_initialize_failure_sets_failed_status() -> None:
    class BoomApp(AppBase[EmptyAppConfig]):
        async def initialize(self) -> None:
            raise RuntimeError("boom")

    app = object.__new__(BoomApp)
    wrapper = _make_wrapper(app)
    engine = _make_bare_engine()

    with pytest.raises(RuntimeError, match="boom"):
        await AppEngine._AppEngine__initialize_app(engine, wrapper)  # type: ignore[attr-defined]

    assert wrapper.status == AppStatus.FAILED


# ---------------------------------------------------------------------------
# context_logger must not leak out of initialize/terminate.
# ---------------------------------------------------------------------------


async def test_initialize_app_resets_context_logger() -> None:
    class MyApp(AppBase[EmptyAppConfig]):
        async def initialize(self) -> None:
            await super().initialize()

    sentinel = MagicMock(name="outer-logger")
    token = context_logger.set(sentinel)
    try:
        app = object.__new__(MyApp)
        wrapper = _make_wrapper(app)
        engine = _make_bare_engine()
        await AppEngine._AppEngine__initialize_app(engine, wrapper)  # type: ignore[attr-defined]
        # After initialize returns, the engine's context logger must be restored.
        assert context_logger.get() is sentinel
    finally:
        context_logger.reset(token)


# ---------------------------------------------------------------------------
# Per-app lock serializes lifecycle transitions.
# ---------------------------------------------------------------------------


async def test_get_app_lock_is_stable_per_name() -> None:
    engine = _make_bare_engine()
    lock_a1 = engine._AppEngine__get_app_lock("a")  # type: ignore[attr-defined]
    lock_a2 = engine._AppEngine__get_app_lock("a")  # type: ignore[attr-defined]
    lock_b = engine._AppEngine__get_app_lock("b")  # type: ignore[attr-defined]
    assert lock_a1 is lock_a2
    assert lock_a1 is not lock_b


async def test_terminate_does_not_interleave_with_start() -> None:
    """A terminate call for an app must wait for an in-flight start to finish.

    We drive __start_app and __terminate_app concurrently for the same
    registration and assert their critical sections never overlap.
    """
    engine = _make_bare_engine()

    events: list[str] = []

    async def fake_start_unlocked(reg: AppRegistration) -> None:
        events.append("start-begin")
        await asyncio.sleep(0.02)
        events.append("start-end")

    async def fake_terminate_unlocked(
        reg: AppRegistration,
        *,
        mark_entities_unavailable: bool = True,
    ) -> None:
        events.append("term-begin")
        await asyncio.sleep(0.02)
        events.append("term-end")

    setattr(engine, "_AppEngine__start_app_unlocked", fake_start_unlocked)  # noqa: B010
    setattr(engine, "_AppEngine__terminate_app_unlocked", fake_terminate_unlocked)  # noqa: B010

    reg = AppRegistration(
        app_class=AppBase,
        app_name="app",
        app_path="/x.py",
        config=EmptyAppConfig(),
        logging_config_name="apps",
        active_instance=None,
    )

    await asyncio.gather(
        engine._AppEngine__start_app(reg),  # type: ignore[attr-defined]
        engine._AppEngine__terminate_app(reg),  # type: ignore[attr-defined]
    )

    # Whichever ran first, its begin/end must be contiguous (no interleave).
    assert events in (
        ["start-begin", "start-end", "term-begin", "term-end"],
        ["term-begin", "term-end", "start-begin", "start-end"],
    )


# ---------------------------------------------------------------------------
# Replacing a registration removes the stale one from its path bucket.
# ---------------------------------------------------------------------------


class _NoopApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        await super().initialize()


async def test_reregistration_replaces_stale_registration_in_path_bucket() -> None:
    engine = _make_bare_engine()

    # Make start a no-op so we only exercise the registration bookkeeping.
    async def noop_start(reg: AppRegistration) -> None:
        pass

    setattr(engine, "_AppEngine__start_app_unlocked", noop_start)  # noqa: B010

    path = "/apps/foo_apps.py"

    await engine.register_app(_NoopApp, "app", path, EmptyAppConfig(), None)
    await engine.register_app(_NoopApp, "app", path, EmptyAppConfig(), None)

    path_bucket = engine._AppEngine__apps_by_path[path]  # type: ignore[attr-defined]
    assert len(path_bucket) == 1
    # The single surviving registration is the current one.
    current = engine._AppEngine__app_registrations["app"]  # type: ignore[attr-defined]
    assert next(iter(path_bucket)) is current


# ---------------------------------------------------------------------------
# register_app returns an honest AppActionResult + validates.
# ---------------------------------------------------------------------------


async def test_register_app_rejects_running_duplicate() -> None:
    engine = _make_bare_engine()

    async def noop_start(reg: AppRegistration) -> None:
        # Simulate a successful start by marking the instance RUNNING.
        reg.active_instance = _make_wrapper(object.__new__(_NoopApp), status=AppStatus.RUNNING)

    setattr(engine, "_AppEngine__start_app_unlocked", noop_start)  # noqa: B010

    first = await engine.register_app(_NoopApp, "dup", "/x.py", EmptyAppConfig(), None)
    assert first.success is True

    second = await engine.register_app(_NoopApp, "dup", "/x.py", EmptyAppConfig(), None)
    assert second.success is False
    assert "already registered and running" in second.message


async def test_register_app_reports_failed_start() -> None:
    engine = _make_bare_engine()

    async def failing_start(reg: AppRegistration) -> None:
        reg.active_instance = None  # simulates teardown after failed init

    setattr(engine, "_AppEngine__start_app_unlocked", failing_start)  # noqa: B010

    result = await engine.register_app(_NoopApp, "app", "/x.py", EmptyAppConfig(), None)
    assert result.success is False
    assert "failed to start" in result.message


async def test_register_app_rejects_non_appbase_class() -> None:
    engine = _make_bare_engine()

    class NotAnApp:
        pass

    result = await engine.register_app(NotAnApp, "app", "/x.py", None, None)  # type: ignore[arg-type]
    assert result.success is False
    assert "subclass of AppBase" in result.message


async def test_register_app_rejects_bad_config() -> None:
    engine = _make_bare_engine()

    result = await engine.register_app(_NoopApp, "app", "/x.py", object(), None)  # type: ignore[arg-type]
    assert result.success is False
    assert "AppConfigBase" in result.message


# ---------------------------------------------------------------------------
# restart_app must report failure when the app fails to start.
# ---------------------------------------------------------------------------


async def test_restart_app_reports_failure_when_app_does_not_start() -> None:
    engine = _make_bare_engine()

    reg = AppRegistration(
        app_class=_NoopApp,
        app_name="app",
        app_path="/x.py",
        config=EmptyAppConfig(),
        logging_config_name="apps",
        active_instance=None,
    )
    engine._AppEngine__app_registrations["app"] = reg  # type: ignore[attr-defined]

    async def fake_reload(registration: AppRegistration) -> None:
        registration.active_instance = None  # app failed to come back up

    setattr(engine, "_AppEngine__reload_app", fake_reload)  # noqa: B010

    result = await engine.restart_app("app")
    assert result.success is False
    assert "failed to start" in result.message


async def test_restart_app_reports_success_when_running() -> None:
    engine = _make_bare_engine()

    reg = AppRegistration(
        app_class=_NoopApp,
        app_name="app",
        app_path="/x.py",
        config=EmptyAppConfig(),
        logging_config_name="apps",
        active_instance=None,
    )
    engine._AppEngine__app_registrations["app"] = reg  # type: ignore[attr-defined]

    async def fake_reload(registration: AppRegistration) -> None:
        registration.active_instance = _make_wrapper(
            object.__new__(_NoopApp),
            status=AppStatus.RUNNING,
        )

    setattr(engine, "_AppEngine__reload_app", fake_reload)  # noqa: B010

    result = await engine.restart_app("app")
    assert result.success is True
    assert "restarted" in result.message


# ---------------------------------------------------------------------------
# Multi-plugin error message is a plain string, not a tuple.
# ---------------------------------------------------------------------------


def test_multi_plugin_error_message_is_string() -> None:
    wrapper = AppWrapper(
        config=EmptyAppConfig(),
        app_name="app",
        filepath="/x.py",
        module_name="m",
        class_name="C",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs="C.app",
    )

    wrapper.plugins[AppPlugin] = {"a": MagicMock(), "b": MagicMock()}

    with pytest.raises(DomovoyError) as exc:
        wrapper.get_plugin(AppPlugin)

    (arg,) = exc.value.args
    assert isinstance(arg, str)
    assert "multiple plugins" in arg


# ---------------------------------------------------------------------------
# A callback for a non-RUNNING app is skipped, not run at CRITICAL.
# ---------------------------------------------------------------------------


async def test_instrumented_callback_skips_when_not_running() -> None:
    wrapper = AppWrapper(
        config=EmptyAppConfig(),
        app_name="app",
        filepath="/x.py",
        module_name="m",
        class_name="C",
        status=AppStatus.TERMINATED,
        logging_config_name="test",
        app_name_for_logs="C.app",
    )

    ran = False

    def cb() -> None:
        nonlocal ran
        ran = True

    instrumented = wrapper.instrument_app_callback(cb)
    await instrumented("event-1")

    assert ran is False


async def test_instrumented_callback_runs_when_running() -> None:
    wrapper = AppWrapper(
        config=EmptyAppConfig(),
        app_name="app",
        filepath="/x.py",
        module_name="m",
        class_name="C",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs="C.app",
    )

    ran = False

    def cb() -> None:
        nonlocal ran
        ran = True

    instrumented = wrapper.instrument_app_callback(cb)
    await instrumented("event-1")

    assert ran is True


# ---------------------------------------------------------------------------
# The callback wrapper re-raises CancelledError instead of swallowing it.
# ---------------------------------------------------------------------------


async def test_handle_exception_wrapper_reraises_cancelled_error() -> None:
    wrapper = AppWrapper(
        config=EmptyAppConfig(),
        app_name="app",
        filepath="/x.py",
        module_name="m",
        class_name="C",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs="C.app",
    )

    async def cb(_callback_id: str) -> None:
        raise asyncio.CancelledError

    def true_cb() -> None:
        pass

    decorated = wrapper.handle_exception_and_logging(true_cb)(cb)

    with pytest.raises(asyncio.CancelledError):
        await decorated("event-1")


async def test_handle_exception_wrapper_swallows_regular_exception() -> None:
    wrapper = AppWrapper(
        config=EmptyAppConfig(),
        app_name="app",
        filepath="/x.py",
        module_name="m",
        class_name="C",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs="C.app",
    )

    async def cb(_callback_id: str) -> None:
        raise ValueError("kaboom")

    def true_cb() -> None:
        pass

    decorated = wrapper.handle_exception_and_logging(true_cb)(cb)

    # Regular exceptions are logged and swallowed (app isolation contract).
    await decorated("event-1")
