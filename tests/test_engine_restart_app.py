from __future__ import annotations

from domovoy.core.app_infra import AppStatus
from domovoy.core.engine.engine import AppEngine


async def test_restart_app_unknown_returns_false() -> None:
    # Bypass __init__ to avoid global config / network service wiring; we are
    # exercising the restart_app surface in isolation.
    engine = AppEngine.__new__(AppEngine)
    # Use setattr with the mangled name: `engine.__app_registrations = {}` would
    # name-mangle to the test-class scope, not the engine's private slot.
    setattr(engine, "_AppEngine__app_registrations", {})  # noqa: B010

    result = await engine.restart_app("does-not-exist")

    assert result.success is False
    assert result.message == "App 'does-not-exist' not found"


async def test_restart_app_calls_reload(monkeypatch) -> None:
    engine = AppEngine.__new__(AppEngine)

    class _StubWrapper:
        # restart_app now inspects the post-reload status to report honestly;
        # a successful restart leaves the app RUNNING.
        status = AppStatus.RUNNING

    class _StubRegistration:
        app_name = "fake"
        active_instance = _StubWrapper()

        def get_app_name_for_logs(self) -> str:
            return "Fake.fake"

    setattr(engine, "_AppEngine__app_registrations", {"fake": _StubRegistration()})  # noqa: B010

    called: dict[str, str] = {}

    async def fake_reload(reg) -> None:
        called["name"] = reg.app_name

    monkeypatch.setattr(engine, "_AppEngine__reload_app", fake_reload)

    result = await engine.restart_app("fake")

    assert result.success is True
    assert called["name"] == "fake"
    assert result.message == "App 'fake' restarted"
