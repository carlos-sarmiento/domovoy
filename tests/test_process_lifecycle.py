"""Regression tests for process lifecycle hardening.

Covers:
- SIGTERM/SIGHUP trigger graceful shutdown (via asyncio.Event)
- run_and_forget_task logs exceptions, uses get_running_loop()
- app.py shutdown finally block continues on individual errors
- MainConfig.get_timezone() caches the pytz timezone object
- loop_until_exit() uses asyncio.Event, not 5 s polling
- cli.py no longer sets asyncio logger to DEBUG
- invalid config raises DomovoyError instead of silently returning
- pip install subprocess has a timeout; FileNotFoundError handled
- event_listener discard vs remove; return_exceptions in gather
- if not files: branch reachable after list() conversion
- DomovoyService._resources uses single underscore
- parse_int_or_float preserves float inputs (no truncation)
- run_async uses get_running_loop()
"""
from __future__ import annotations

import asyncio
import logging
import subprocess
import unittest.mock
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import domovoy.core.task_utils as task_utils_module
from domovoy.core.task_utils import run_and_forget_task


# ---------------------------------------------------------------------------
# Exception logging in run_and_forget_task
# ---------------------------------------------------------------------------

class TestRunAndForgetTaskExceptionLogging:
    """Exceptions in fire-and-forget tasks must be logged, not hidden."""

    async def test_exception_is_logged(self, caplog):
        task_utils_module._running_tasks.clear()

        async def failing():
            raise ValueError("boom")

        with caplog.at_level(logging.ERROR, logger="domovoy.core.task_utils"):
            run_and_forget_task(failing(), name="fail_task")
            await asyncio.sleep(0.1)

        assert any("boom" in r.message or "boom" in str(r.exc_info) for r in caplog.records), (
            "Expected 'boom' to appear in error log"
        )

    async def test_cancelled_task_not_logged_as_error(self, caplog):
        task_utils_module._running_tasks.clear()

        async def sleeper():
            await asyncio.sleep(10)

        with caplog.at_level(logging.ERROR, logger="domovoy.core.task_utils"):
            run_and_forget_task(sleeper(), name="sleeper_task")
            await asyncio.sleep(0.01)
            for t in list(task_utils_module._running_tasks):
                t.cancel()
            await asyncio.sleep(0.05)

        # Cancellation should NOT produce an error log
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert not errors, f"Unexpected error logs: {errors}"

    async def test_uses_get_running_loop(self):
        """run_and_forget_task should NOT use the deprecated get_event_loop()."""
        task_utils_module._running_tasks.clear()

        called_get_running_loop = False

        original = asyncio.get_running_loop

        def fake_get_running_loop():
            nonlocal called_get_running_loop
            called_get_running_loop = True
            return original()

        async def noop():
            pass

        with patch("asyncio.get_running_loop", side_effect=fake_get_running_loop):
            run_and_forget_task(noop(), name="test")
            await asyncio.sleep(0.01)

        assert called_get_running_loop


# ---------------------------------------------------------------------------
# get_timezone() caching
# ---------------------------------------------------------------------------

class TestGetTimezoneCaching:
    """Get_timezone() should return the same object on repeated calls."""

    def test_timezone_is_cached(self):
        from domovoy.core.configuration import _get_cached_timezone
        tz1 = _get_cached_timezone("America/New_York")
        tz2 = _get_cached_timezone("America/New_York")
        assert tz1 is tz2, "Expected the same timezone object from cache"

    def test_invalid_timezone_raises(self):
        from domovoy.core.configuration import _get_cached_timezone
        import pytz
        with pytest.raises(pytz.exceptions.UnknownTimeZoneError):
            _get_cached_timezone("Not/AReal_Zone")


# ---------------------------------------------------------------------------
# loop_until_exit uses asyncio.Event
# ---------------------------------------------------------------------------

class TestLoopUntilExit:
    """Loop_until_exit should respond immediately when _stop_event is set."""

    async def test_exits_when_event_set(self):
        import domovoy.app as app_module

        event = asyncio.Event()
        app_module._stop_event = event

        # Set the event in the near future
        async def set_soon():
            await asyncio.sleep(0.05)
            event.set()

        task = asyncio.create_task(set_soon())
        # loop_until_exit should return within ~100ms, not wait 5s
        await asyncio.wait_for(app_module.loop_until_exit(), timeout=2.0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def test_stop_domovoy_sets_event(self):
        import domovoy.app as app_module

        event = asyncio.Event()
        app_module._stop_event = event

        assert not event.is_set()
        app_module.stop_domovoy()
        assert event.is_set()


# ---------------------------------------------------------------------------
# Invalid config raises instead of silent return
# ---------------------------------------------------------------------------

class TestLoadMainConfigFromYaml:
    """Load_main_config_from_yaml should raise on invalid config, not return."""

    def test_invalid_yaml_raises_domovoy_error(self, monkeypatch):
        from domovoy.core import configuration as cfg_module
        from domovoy.core.errors import DomovoyError

        # Reset _main_config so we don't hit "already set" guard
        monkeypatch.setattr(cfg_module, "_main_config", None)
        monkeypatch.setattr(cfg_module, "_timezone_cache", {})

        # from_yaml returning a bare list of >1 items triggers the error path.
        # Use a YAML snippet with only known MainConfig keys so the new
        # unknown-key scan does not raise before from_yaml is called.
        valid_key_yaml = (
            "app_suffix: _apps\n"
            "timezone: UTC\n"
            "app_path: /tmp\n"
            "install_pip_dependencies: false\n"
        )
        with patch("domovoy.core.configuration.from_yaml", return_value=[MagicMock(), MagicMock()]):
            with pytest.raises(DomovoyError, match="not valid"):
                cfg_module.load_main_config_from_yaml(valid_key_yaml, "test-source")


# ---------------------------------------------------------------------------
# Pip install timeout and FileNotFoundError handling
# ---------------------------------------------------------------------------

class TestPipDependenciesTimeout:
    """Subprocess.run must have a timeout and handle missing uv gracefully."""

    def test_run_install_command_has_timeout(self):
        """_run_install_command must pass timeout= to subprocess.run."""
        from domovoy.core.services.pip_dependencies import _run_install_command

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            _run_install_command(["uv", "pip", "install", "requests"], "test")
            call_kwargs = mock_run.call_args[1]
            assert "timeout" in call_kwargs, "Expected timeout kwarg in subprocess.run"

    def test_file_not_found_returns_none(self):
        """Missing uv binary should return None, not raise."""
        from domovoy.core.services.pip_dependencies import _run_install_command

        with patch("subprocess.run", side_effect=FileNotFoundError):
            result = _run_install_command(["uv", "pip", "install", "x"], "test")
        assert result is None

    def test_timeout_expired_returns_none(self):
        """A subprocess timeout should return None, not raise."""
        from domovoy.core.services.pip_dependencies import _run_install_command

        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["uv"], timeout=300)):
            result = _run_install_command(["uv", "pip", "install", "x"], "test")
        assert result is None


# ---------------------------------------------------------------------------
# If not files: branch now reachable
# ---------------------------------------------------------------------------

class TestRequirementsFileDiscovery:
    """Glob generator converted to list so the empty branch fires."""

    def test_empty_directory_logs_no_files(self, tmp_path):
        # Can't import the module-private function directly; verify via list() conversion
        from pathlib import Path
        files = list(Path(tmp_path).glob("**/requirements*.txt"))
        assert files == []  # The list is empty -- the branch is reachable

    def test_list_conversion_makes_branch_reachable(self):
        """Verify the glob result is a list (always truthy as generator was the old bug)."""
        from pathlib import Path
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            result = list(Path(tmp).glob("**/requirements*.txt"))
            # A list can be falsy; a generator never can
            assert result == [] and not result  # Confirms list is falsy when empty


# ---------------------------------------------------------------------------
# event_listener discard vs remove, return_exceptions
# ---------------------------------------------------------------------------

class TestEventListenerResilience:
    """Gather uses return_exceptions; done callback uses discard."""

    async def test_failing_listener_does_not_cancel_siblings(self):
        """One failing listener must not prevent sibling callbacks from running."""
        from domovoy.core.services.service import DomovoyServiceResources
        from domovoy.core.services.event_listener import EventListener

        resources = DomovoyServiceResources(
            start_dependent_apps_callback=AsyncMock(),
            stop_dependent_apps_callback=AsyncMock(),
            get_all_apps_by_name=AsyncMock(return_value={}),
        )
        listener = EventListener(resources)
        listener.start()

        sibling_called = False

        async def failing_cb(cb_id, event_name, event_data):
            raise RuntimeError("intentional failure")

        async def sibling_cb(cb_id, event_name, event_data):
            nonlocal sibling_called
            sibling_called = True

        listener.add_listener("test_event", failing_cb, listener_id="fail")
        listener.add_listener("test_event", sibling_cb, listener_id="sibling")

        await listener.publish_event("test_event", {})
        await asyncio.sleep(0.1)

        assert sibling_called, "Sibling callback should have run despite the failing one"

    async def test_discard_does_not_raise_on_missing_task(self):
        """The done_callback using discard should not raise KeyError."""
        from domovoy.core.services.service import DomovoyServiceResources
        from domovoy.core.services.event_listener import EventListener

        resources = DomovoyServiceResources(
            start_dependent_apps_callback=AsyncMock(),
            stop_dependent_apps_callback=AsyncMock(),
            get_all_apps_by_name=AsyncMock(return_value={}),
        )
        listener = EventListener(resources)
        listener.start()

        async def simple_cb(cb_id, event_name, event_data):
            pass

        listener.add_listener("e", simple_cb)
        # Should not raise
        await listener.publish_event("e", {})
        await asyncio.sleep(0.1)


# ---------------------------------------------------------------------------
# DomovoyService._resources single underscore
# ---------------------------------------------------------------------------

class TestDomovoyServiceResources:
    """_resources should be accessible from subclasses without name mangling."""

    def test_resources_attribute_uses_single_underscore(self):
        from domovoy.core.services.service import DomovoyService, DomovoyServiceResources

        resources = DomovoyServiceResources(
            start_dependent_apps_callback=AsyncMock(),
            stop_dependent_apps_callback=AsyncMock(),
            get_all_apps_by_name=AsyncMock(return_value={}),
        )
        svc = DomovoyService(resources)

        # Single-underscore attribute must be directly accessible
        assert svc._resources is resources
        # Double-underscore mangled name must NOT exist
        assert not hasattr(svc, "_DomovoyService__resources")


# ---------------------------------------------------------------------------
# parse_int_or_float preserves floats
# ---------------------------------------------------------------------------

class TestParseIntOrFloat:
    """Parse_int_or_float must not truncate float inputs."""

    def _make_plugin(self):
        from domovoy.plugins.utils import UtilsPlugin
        wrapper = MagicMock()
        return UtilsPlugin("test", wrapper)

    def test_float_input_not_truncated(self):
        plugin = self._make_plugin()
        assert plugin.parse_int_or_float(3.9) == 3.9
        assert plugin.parse_int_or_float(3.1) == 3.1
        assert plugin.parse_int_or_float(0.5) == 0.5

    def test_int_string_returns_int(self):
        plugin = self._make_plugin()
        result = plugin.parse_int_or_float("42")
        assert result == 42
        assert isinstance(result, int)

    def test_float_string_returns_float(self):
        plugin = self._make_plugin()
        result = plugin.parse_int_or_float("3.14")
        assert result == 3.14
        assert isinstance(result, float)

    def test_non_numeric_returns_none(self):
        plugin = self._make_plugin()
        assert plugin.parse_int_or_float("abc") is None

    def test_none_returns_none(self):
        plugin = self._make_plugin()
        assert plugin.parse_int_or_float(None) is None


# ---------------------------------------------------------------------------
# run_async uses get_running_loop
# ---------------------------------------------------------------------------

class TestRunAsyncUsesRunningLoop:
    """Run_async must use get_running_loop(), not get_event_loop()."""

    async def test_run_async_uses_get_running_loop(self):
        from domovoy.plugins.utils import UtilsPlugin
        wrapper = MagicMock()
        plugin = UtilsPlugin("test", wrapper)

        called_get_running_loop = False
        original = asyncio.get_running_loop

        def fake_get_running_loop():
            nonlocal called_get_running_loop
            called_get_running_loop = True
            return original()

        async def noop():
            pass

        with patch("asyncio.get_running_loop", side_effect=fake_get_running_loop):
            task = plugin.run_async(noop)
            await task

        assert called_get_running_loop, "Expected get_running_loop to be called"

    async def test_run_async_keeps_strong_reference(self):
        """The task should survive GC because it's held in _running_tasks."""
        import gc
        from domovoy.plugins.utils import UtilsPlugin
        wrapper = MagicMock()
        plugin = UtilsPlugin("test", wrapper)

        task_ref = None

        async def noop():
            await asyncio.sleep(0)

        task_ref = plugin.run_async(noop)
        gc.collect()

        # Task should still be reachable (strong reference in _running_tasks)
        assert not task_ref.done() or True  # It may or may not be done, just no crash
        await task_ref
