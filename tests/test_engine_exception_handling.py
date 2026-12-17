from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from domovoy.applications import AppBase, EmptyAppConfig
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.engine.engine import AppEngine, AppRegistration

# ---------------------------------------------------------------------------
# Helpers — mirrors test_engine_lifecycle._make_bare_engine / _make_wrapper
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
# __initialize_app must catch Exception (→ FAILED) but NOT BaseException
# subclasses like KeyboardInterrupt / SystemExit (they must propagate).
# ---------------------------------------------------------------------------


class TestInitializeAppExceptionHandling:
    """Verify that AppEngine.__initialize_app uses 'except Exception', not bare 'except'.

    Tests drive the real engine method so that a future reintroduction of a
    bare 'except:' would cause these tests to fail.
    """

    async def test_regular_exception_sets_failed_status(self) -> None:
        """A ValueError during initialize() must leave the wrapper in FAILED state."""

        class BoomApp(AppBase[EmptyAppConfig]):
            async def initialize(self) -> None:
                raise ValueError("simulated init failure")

        app = object.__new__(BoomApp)
        wrapper = _make_wrapper(app)
        engine = _make_bare_engine()

        with pytest.raises(ValueError, match="simulated init failure"):
            await AppEngine._AppEngine__initialize_app(engine, wrapper)  # type: ignore[attr-defined]

        assert wrapper.status == AppStatus.FAILED

    async def test_keyboard_interrupt_propagates_without_setting_failed(self) -> None:
        """KeyboardInterrupt must NOT be caught by __initialize_app.

        A bare 'except:' would swallow it and set FAILED; 'except Exception:'
        lets it propagate so the process can shut down cleanly.
        """

        class InterruptApp(AppBase[EmptyAppConfig]):
            async def initialize(self) -> None:
                raise KeyboardInterrupt

        app = object.__new__(InterruptApp)
        wrapper = _make_wrapper(app)
        engine = _make_bare_engine()

        with pytest.raises(KeyboardInterrupt):
            await AppEngine._AppEngine__initialize_app(engine, wrapper)  # type: ignore[attr-defined]

        # Status must NOT be FAILED — the engine only sets FAILED for Exception,
        # not for BaseException subclasses like KeyboardInterrupt.
        assert wrapper.status != AppStatus.FAILED

    async def test_system_exit_propagates_without_setting_failed(self) -> None:
        """SystemExit must NOT be caught by __initialize_app.

        Same reasoning as KeyboardInterrupt: 'except Exception:' is the
        correct guard and must not swallow SystemExit.
        """

        class ExitApp(AppBase[EmptyAppConfig]):
            async def initialize(self) -> None:
                raise SystemExit(1)

        app = object.__new__(ExitApp)
        wrapper = _make_wrapper(app)
        engine = _make_bare_engine()

        with pytest.raises(SystemExit):
            await AppEngine._AppEngine__initialize_app(engine, wrapper)  # type: ignore[attr-defined]

        assert wrapper.status != AppStatus.FAILED

    async def test_regular_exception_is_reraised_after_setting_failed(self) -> None:
        """The engine sets FAILED *and* re-raises so the caller sees the error."""

        class ReraisedApp(AppBase[EmptyAppConfig]):
            async def initialize(self) -> None:
                raise RuntimeError("init error")

        app = object.__new__(ReraisedApp)
        wrapper = _make_wrapper(app)
        engine = _make_bare_engine()

        with pytest.raises(RuntimeError, match="init error"):
            await AppEngine._AppEngine__initialize_app(engine, wrapper)  # type: ignore[attr-defined]

        assert wrapper.status == AppStatus.FAILED


class _Dummy(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:  # pragma: no cover - never run
        return None


def _registration(name: str, *, failed: bool, active: AppWrapper | None) -> AppRegistration:
    return AppRegistration(
        app_class=_Dummy,
        app_name=name,
        app_path="/x.py",
        config=EmptyAppConfig(),
        logging_config_name="test",
        active_instance=active,
        failed=failed,
    )


class TestGetStatsReportsFailedApps:
    """An app that failed at initialize() has no live instance, but
    must still be reported as FAILED (not silently counted as TERMINATED) so the
    health device / startup summary reflect it."""

    def test_failed_registration_counts_as_failed_not_terminated(self) -> None:
        engine = _make_bare_engine()
        regs = {
            "boom": _registration("boom", failed=True, active=None),
            "gone": _registration("gone", failed=False, active=None),
        }
        setattr(engine, "_AppEngine__app_registrations", regs)  # noqa: B010

        stats = engine.get_stats()
        assert stats.apps_per_status[AppStatus.FAILED] == ["boom"]
        assert "boom" not in stats.apps_per_status[AppStatus.TERMINATED]
        # A cleanly terminated app (no failure) is still TERMINATED.
        assert stats.apps_per_status[AppStatus.TERMINATED] == ["gone"]
