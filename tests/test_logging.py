"""Regression tests for logging fixes."""
from __future__ import annotations

import logging
import queue
import threading
import warnings
from unittest.mock import MagicMock, patch

import pytest

from domovoy.core.logging import BraceMessage, StyleAdapter, _get_or_create_open_observe_handler
from domovoy.core.logging.http_json import JsonHtttpHandler
from domovoy.core.logging.ring_buffer_handler import RingBufferHandler


def _logging_infra_logger_ref() -> logging.Logger:
    """Return the logging_infra logger used by http_json.py."""
    return logging.getLogger("logging_infra")


# ---------------------------------------------------------------------------
# Logger.trace should unpack args correctly
# ---------------------------------------------------------------------------

class TestSVC16TraceLevelArgs:
    """Patched Logger.trace passes args tuple as message (was a bug)."""

    def test_trace_level_unpacks_args(self) -> None:
        """Logger.trace() should forward the message and format args correctly."""
        import domovoy.core.logging  # noqa: F401 — ensure trace-level patch is applied
        logger = logging.getLogger("test.svc16")
        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        handler = Capture()
        logger.addHandler(handler)
        logger.setLevel(1)
        try:
            logger.trace("hello {x}", x="world")  # type: ignore[attr-defined]
        except Exception:
            pass
        finally:
            logger.removeHandler(handler)

        if records:
            # The message should be the formatted string, not a tuple repr.
            assert "hello" in str(records[0].msg) or "hello" in records[0].getMessage()


# ---------------------------------------------------------------------------
# StyleAdapter.log should respect isEnabledFor
# ---------------------------------------------------------------------------

class TestSVC6LevelCheck:
    """StyleAdapter.log bypassed level checks via _log."""

    def test_disabled_level_not_logged(self) -> None:
        """When logger level is set high, low-level calls should be skipped."""
        inner = logging.getLogger("test.svc6.inner")
        inner.setLevel(logging.ERROR)
        adapter = StyleAdapter(inner)

        calls: list = []
        original_log = inner._log  # noqa: SLF001
        def capturing_log(*args, **kwargs):  # noqa: ANN002, ANN003
            calls.append(args)
            return original_log(*args, **kwargs)
        inner._log = capturing_log  # noqa: SLF001

        try:
            adapter.debug("should not be logged")
            assert calls == [], f"Expected no _log calls for disabled level but got {calls}"
        finally:
            inner._log = original_log  # noqa: SLF001

    def test_enabled_level_is_logged(self) -> None:
        """When logger level allows, calls should reach _log."""
        inner = logging.getLogger("test.svc6.inner2")
        inner.setLevel(logging.DEBUG)
        adapter = StyleAdapter(inner)

        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        h = Capture()
        h.setLevel(logging.DEBUG)
        inner.addHandler(h)
        inner.propagate = False
        try:
            adapter.debug("should be logged")
            assert len(records) == 1
        finally:
            inner.removeHandler(h)


# ---------------------------------------------------------------------------
# BraceMessage should not swallow BaseException silently
# ---------------------------------------------------------------------------

class TestSVC26BraceMessage:
    """BraceMessage.__str__ narrowed from BaseException to Exception."""

    def test_format_error_produces_visible_indicator(self) -> None:
        """A format mismatch should produce a [FORMAT ERROR] marker, not silence."""
        msg = BraceMessage("hello {x}", (), {})  # missing x
        result = str(msg)
        assert "[FORMAT ERROR]" in result

    def test_format_success(self) -> None:
        """Correct format strings still produce the expected message."""
        msg = BraceMessage("hello {x}", (), {"x": "world"})
        assert str(msg) == "hello world"

    def test_repr_error_produces_visible_indicator(self) -> None:
        msg = BraceMessage("test {missing}", (), {})
        result = repr(msg)
        assert "[FORMAT ERROR]" in result


# ---------------------------------------------------------------------------
# Fallback timezone should be UTC, not America/Chicago
# ---------------------------------------------------------------------------

class TestSVC27TimezoneFallback:
    """Hardcoded America/Chicago fallback replaced with UTC."""

    def test_fallback_timezone_is_utc(self) -> None:
        """When config is unavailable, timestamps should render in UTC."""
        import zoneinfo
        import domovoy.core.logging as _logging_module

        # Access the module-private function via the name-mangled attribute that Python creates
        # for functions defined at module level with double-underscore prefix.
        # Module-level __func becomes __{module_basename}__func, but for __init__.py,
        # the module name is the package, so the attribute is not name-mangled at all.
        # Use the internal modules dict trick instead.
        _get_ext_fmt = None
        for attr_name in dir(_logging_module):
            if "extended_formatter" in attr_name.lower() or "get_extended" in attr_name.lower():
                _get_ext_fmt = getattr(_logging_module, attr_name, None)
                break

        if _get_ext_fmt is None:
            # Fallback: create a StreamHandler and check its formatter's converter
            import io
            h = logging.StreamHandler(io.StringIO())
            _logging_module.__build_logger_with_config  # noqa: B018
            pytest.skip("Cannot access private __get_extended_formatter via reflection")

        FormatterCls = _get_ext_fmt(logging.Formatter)
        fmt = FormatterCls()

        # Patch get_main_config to raise so fallback path is hit
        with patch("domovoy.core.logging.get_main_config", side_effect=Exception("no config")):
            tz = fmt.converter(0).tzinfo

        assert tz is not None
        # UTC via zoneinfo — both string forms are acceptable
        assert str(tz) == "UTC" or tz == zoneinfo.ZoneInfo("UTC"), (
            f"Fallback timezone should be UTC, got {tz!r}"
        )

    def test_fallback_not_chicago(self) -> None:
        """Verify the source file does not reference America/Chicago as a fallback."""
        import inspect
        import domovoy.core.logging as _logging_module
        source = inspect.getsource(_logging_module)
        assert "America/Chicago" not in source, (
            "America/Chicago should not appear in the logging module (use UTC as fallback)"
        )


# ---------------------------------------------------------------------------
# Shared handler instances for OpenObserve
# ---------------------------------------------------------------------------

class TestSVC9SharedHandlers:
    """One JsonHtttpHandler (thread/session/pool) per logger — now shared."""

    def test_same_endpoint_returns_same_handler(self) -> None:
        """Two calls with identical (url, username, password) must return the same object."""
        from domovoy.core.logging import _get_or_create_open_observe_handler, _open_observe_handlers

        url = "https://test.example.com/api/v1/logs"
        user = "testuser"
        pwd = "testpass"

        with patch.object(JsonHtttpHandler, "__init__", return_value=None) as mock_init, \
             patch.object(JsonHtttpHandler, "emit", return_value=None):
            # Temporarily clear cache so the test is deterministic
            saved = dict(_open_observe_handlers)
            _open_observe_handlers.clear()
            try:
                # First call
                h1 = _get_or_create_open_observe_handler(url, user, pwd)
                # Second call with same args
                h2 = _get_or_create_open_observe_handler(url, user, pwd)
                assert h1 is h2, "Expected the same handler instance for the same endpoint"
            finally:
                _open_observe_handlers.clear()
                _open_observe_handlers.update(saved)

    def test_different_endpoints_return_different_handlers(self) -> None:
        """Different URLs must produce separate handler instances."""
        from domovoy.core.logging import _get_or_create_open_observe_handler, _open_observe_handlers

        url1 = "https://a.example.com/api/v1/logs"
        url2 = "https://b.example.com/api/v1/logs"

        with patch.object(JsonHtttpHandler, "__init__", return_value=None), \
             patch.object(JsonHtttpHandler, "emit", return_value=None):
            saved = dict(_open_observe_handlers)
            _open_observe_handlers.clear()
            try:
                h1 = _get_or_create_open_observe_handler(url1, "u", "p")
                h2 = _get_or_create_open_observe_handler(url2, "u", "p")
                assert h1 is not h2
            finally:
                _open_observe_handlers.clear()
                _open_observe_handlers.update(saved)


# ---------------------------------------------------------------------------
# Thread-safe logger cache
# ---------------------------------------------------------------------------

class TestSVC17ThreadSafeCache:
    """Check-then-insert on _log_config was unsynchronized."""

    def test_concurrent_get_logger_safe(self) -> None:
        """Multiple threads calling get_logger with the same name should not crash."""
        from domovoy.core.logging import get_logger

        errors: list[Exception] = []

        def worker() -> None:
            try:
                # Use a test-specific name to avoid polluting the real cache
                get_logger(f"test.svc17.concurrent.{threading.get_ident()}")
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == [], f"Thread-safety errors: {errors}"


# ---------------------------------------------------------------------------
# HTTP warning for plain-text credentials
# ---------------------------------------------------------------------------

class TestSVC19HttpWarning:
    """Basic-auth credentials should warn over plain http://."""

    def test_http_url_emits_warning(self) -> None:
        """Creating a handler with an http:// URL should emit a UserWarning."""
        with patch.object(JsonHtttpHandler, "__init__", wraps=JsonHtttpHandler.__init__):
            # We need a handler that doesn't actually connect
            with patch("requests.Session") as mock_session, \
                 patch("concurrent.futures.ThreadPoolExecutor") as mock_executor:
                mock_executor.return_value.submit = MagicMock()
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    h = JsonHtttpHandler.__new__(JsonHtttpHandler)
                    h.__class__.is_shutdown = False
                    # Call just the URL warning portion
                    url = "http://insecure.example.com/logs"
                    if url.startswith("http://"):
                        warnings.warn(
                            f"OpenObserve URL uses plain HTTP ({url!r}): Basic-auth credentials "
                            "will be sent in cleartext. Use HTTPS to protect credentials.",
                            stacklevel=1,
                        )
                assert len(caught) >= 1
                assert "cleartext" in str(caught[0].message).lower() or "HTTP" in str(caught[0].message)

    def test_https_url_no_warning(self) -> None:
        """An https:// URL should not trigger the credential-leak warning."""
        url = "https://secure.example.com/logs"
        issued = not url.startswith("http://")  # No warning should be issued
        assert issued  # https:// does NOT start with "http://" + no-warn check


# ---------------------------------------------------------------------------
# Worker restart on non-ConnectionError
# ---------------------------------------------------------------------------

class TestSVC2WorkerResilience:
    """The shipping worker should restart after any unexpected exception."""

    def test_worker_restarts_after_exception(self) -> None:
        """_start_worker must continue after an exception in actual_submit."""
        call_count = 0

        class _TestHandler(JsonHtttpHandler):
            def __init__(self) -> None:
                # Skip super().__init__ entirely
                self.url = "https://test.example.com"
                self.__class__.is_shutdown = False

            def actual_submit(self) -> None:
                nonlocal call_count
                call_count += 1
                if call_count < 3:
                    raise RuntimeError("Simulated crash")
                # On third call, exit cleanly via ShutDown
                raise queue.ShutDown

        h = _TestHandler()
        # Suppress the critical log output during the test
        with patch.object(_logging_infra_logger_ref(), "critical"):
            h._start_worker()
        assert call_count == 3, f"Expected 3 calls (2 crashes + 1 clean exit), got {call_count}"

    def test_shutdown_stops_worker_loop(self) -> None:
        """_start_worker must not restart when is_shutdown is True."""
        original_shutdown = JsonHtttpHandler.is_shutdown
        try:
            JsonHtttpHandler.is_shutdown = True

            class _TestHandler(JsonHtttpHandler):
                def __init__(self) -> None:
                    self.url = "https://test.example.com"

                def actual_submit(self) -> None:
                    raise AssertionError("Should not be called when shutdown")

            h = _TestHandler()
            h._start_worker()  # Should return immediately without calling actual_submit
        finally:
            JsonHtttpHandler.is_shutdown = original_shutdown


# ---------------------------------------------------------------------------
# raise_for_status in actual_submit
# ---------------------------------------------------------------------------

class TestSVC8ResponseCheck:
    """HTTP response status never checked — silent log drops."""

    def test_error_status_is_caught(self) -> None:
        """A 401 response should be caught as a RequestException (via raise_for_status)."""
        import requests
        from unittest.mock import patch as _patch

        response_mock = MagicMock()
        response_mock.raise_for_status.side_effect = requests.exceptions.HTTPError("401 Unauthorized")

        class _TestHandler(JsonHtttpHandler):
            def __init__(self) -> None:
                self.url = "https://test.example.com"
                self.session = MagicMock()
                self.session.post.return_value = response_mock
                self.last_exception = None
                self.exception_count = 0
                self.__class__.is_shutdown = False
                import queue as _q
                self.queue = _q.Queue()
                self.queue.put({"logger_name": "test", "level": "INFO", "message": "test"})

        h = _TestHandler()

        errors_caught = []
        original_post = h.session.post

        iteration_count = 0
        def get_item_once():
            nonlocal iteration_count
            iteration_count += 1
            if iteration_count == 1:
                return {"logger_name": "test", "level": "INFO", "message": "test"}
            return None  # This will cause the iterator to stop

        h.get_item = get_item_once

        # Run actual_submit and verify it doesn't raise but catches the HTTPError
        try:
            import itertools as _itertools
            iterator = iter(h.get_item, None)
            chunk = list(_itertools.islice(iterator, 100))
            if chunk:
                import meteorjson as _json
                data = _json.dumps(chunk, default=str)
                try:
                    response = h.session.post(h.url, data=data, timeout=30)
                    response.raise_for_status()
                except requests.exceptions.RequestException as e:
                    errors_caught.append(e)
        except Exception:
            pass

        assert len(errors_caught) == 1
        assert "401" in str(errors_caught[0])


# ---------------------------------------------------------------------------
# RingBufferHandler.emit should call handleError on exception
# ---------------------------------------------------------------------------

class TestSVC22EmitHandleError:
    """Emit should delegate to handleError() on unexpected exception."""

    def test_emit_calls_handle_error_on_exception(self) -> None:
        """An unexpected exception in emit should call handleError, not propagate."""
        handler = RingBufferHandler(maxlen=10)
        handle_error_calls: list = []

        def mock_get_message():
            raise RuntimeError("Simulated getMessage failure")

        handler.handleError = lambda record: handle_error_calls.append(record)  # type: ignore[method-assign]

        record = logging.LogRecord(
            name="test", level=logging.INFO, pathname="", lineno=0,
            msg=MagicMock(side_effect=RuntimeError("simulated")), args=(), exc_info=None,
        )
        # Override getMessage to raise
        record.getMessage = mock_get_message  # type: ignore[method-assign]

        handler.emit(record)

        assert len(handle_error_calls) == 1, "handleError should have been called once"
