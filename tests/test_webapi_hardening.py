"""Regression tests for webapi/MCP hardening.

Covers:
  MCP get_logs(since=) TypeError (already fixed; regression guard)
  Duplicate webhook path silently orphans previous registration
  scheduler_event_logger KeyError on missing/cancelled callback
  add_*_callback rescans all callbacks when only registering one (O(n²))
  reuse_callback_id latent ConflictingIdError
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, JobExecutionEvent
from apscheduler.triggers.interval import IntervalTrigger
from multidict import CIMultiDict

from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.logging.ring_buffer_handler import LogEntry
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.core.services.webapi.mcp.server import _coerce_tool_arguments, _dispatch
from domovoy.core.services.webapi.mcp.tools import McpTools
from domovoy.plugins.callbacks.webhook_data import WebhookBody, WebhookData

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_callback_register() -> tuple[CallbackRegister, MagicMock]:
    event_listener = MagicMock()
    event_listener.add_listener = MagicMock()
    event_listener.remove_listener = MagicMock()
    resources = DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
    )
    with patch("domovoy.core.services.callback_register.get_main_config") as mock_config:
        mock_config.return_value.timezone = "UTC"
        register = CallbackRegister(resources, event_listener)
    return register, event_listener


def _make_wrapper(*, status: AppStatus = AppStatus.RUNNING) -> AppWrapper:
    return AppWrapper(
        config=MagicMock(),
        app_name="test_app",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=status,
        logging_config_name="test",
        app_name_for_logs="TestApp.test_app",
    )


def _make_tools(entries: list[LogEntry] | None = None) -> McpTools:
    async def _apps() -> dict[str, Any]:
        return {}

    def _logs(**_: Any) -> list[LogEntry]:
        return entries or []

    return McpTools(get_all_apps_by_name=_apps, get_log_entries=_logs)


# ---------------------------------------------------------------------------
# get_logs(since=) coercion (regression guard — already fixed at HEAD)
# ---------------------------------------------------------------------------


async def test_api5_get_logs_since_string_is_coerced() -> None:
    """_coerce_tool_arguments converts an ISO string to datetime before dispatch."""
    args = _coerce_tool_arguments("get_logs", {"since": "2026-05-07T11:30:00Z"})
    assert isinstance(args["since"], dt.datetime)
    assert args["since"].tzinfo is not None


async def test_api5_get_logs_naive_since_raises_value_error() -> None:
    with pytest.raises(ValueError, match="timezone"):
        _coerce_tool_arguments("get_logs", {"since": "2026-05-07T11:30:00"})


async def test_api5_get_logs_invalid_since_raises_value_error() -> None:
    with pytest.raises(ValueError, match="RFC 3339"):
        _coerce_tool_arguments("get_logs", {"since": "not-a-date"})


async def test_api5_dispatch_with_since_string_returns_filtered_results() -> None:
    """End-to-end: since filter works when passed as a string over MCP wire."""
    entries = [
        LogEntry(
            timestamp=dt.datetime(2026, 5, 7, 11, 0, tzinfo=dt.UTC),
            level="INFO",
            level_no=logging.INFO,
            logger_name="x",
            app_name=None,
            message="old",
        ),
        LogEntry(
            timestamp=dt.datetime(2026, 5, 7, 12, 0, tzinfo=dt.UTC),
            level="INFO",
            level_no=logging.INFO,
            logger_name="x",
            app_name=None,
            message="new",
        ),
    ]
    tools = _make_tools(entries)
    result = await _dispatch(tools, "get_logs", {"since": "2026-05-07T11:30:00Z"})
    payload = json.loads(result[0].text)
    assert [e["message"] for e in payload] == ["new"]


# ---------------------------------------------------------------------------
# Duplicate webhook path rejection
# ---------------------------------------------------------------------------


class TestPlg18DuplicateWebhookRejection:
    def test_first_registration_succeeds(self):
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: WebhookBody) -> None:
            pass

        cb_id = register.add_webhook_callback(wrapper, cb, "notify", None, returns_response=False)
        reg = wrapper.webhook_callbacks[cb_id]
        assert reg.is_registered is True

    def test_duplicate_path_rejected(self):
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb1(body: WebhookBody) -> None:
            pass

        async def cb2(body: WebhookBody) -> None:
            pass

        id1 = register.add_webhook_callback(wrapper, cb1, "notify", None, returns_response=False)
        id2 = register.add_webhook_callback(wrapper, cb2, "notify", None, returns_response=False)

        # The second registration must NOT displace the first.
        reg1 = wrapper.webhook_callbacks[id1]
        reg2 = wrapper.webhook_callbacks[id2]
        assert reg1.is_registered is True
        # Second one is recorded in wrapper but NOT in the path mapping.
        assert reg2.is_registered is False

    def test_first_webhook_still_reachable_after_duplicate_attempt(self):
        """Duplicate attempt must not corrupt the first registration's path mapping."""
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb1(body: WebhookBody) -> None:
            pass

        async def cb2(body: WebhookBody) -> None:
            pass

        id1 = register.add_webhook_callback(wrapper, cb1, "notify", None, returns_response=False)
        register.add_webhook_callback(wrapper, cb2, "notify", None, returns_response=False)

        # Cancelling id1 must not break anything (it's the one in the mapping).
        register.cancel_callback(wrapper, id1)
        # After cancel the path is gone — no residual phantom entry.
        reg1 = wrapper.webhook_callbacks.get(id1)
        assert reg1 is None  # popped by cancel_callback

    def test_different_paths_both_registered(self):
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: WebhookBody) -> None:
            pass

        id_a = register.add_webhook_callback(wrapper, cb, "path_a", None, returns_response=False)
        id_b = register.add_webhook_callback(wrapper, cb, "path_b", None, returns_response=False)

        assert wrapper.webhook_callbacks[id_a].is_registered is True
        assert wrapper.webhook_callbacks[id_b].is_registered is True


# ---------------------------------------------------------------------------
# scheduler_event_logger no longer raises KeyError
# ---------------------------------------------------------------------------


class TestSvc5SchedulerEventLoggerSafety:
    def _make_job_event(self, job_id: str, exception: Exception | None = None) -> MagicMock:
        event = MagicMock(spec=JobExecutionEvent)
        event.code = EVENT_JOB_EXECUTED if exception is None else EVENT_JOB_ERROR
        event.job_id = job_id
        event.exception = exception
        return event

    def test_missing_callback_id_logs_error_and_returns(self):
        """Should log an error and NOT raise KeyError when callback_id is absent."""
        register, _ = _make_callback_register()
        event = self._make_job_event("scheduler-nonexistent", Exception("boom"))

        # Must not raise.
        register.scheduler_event_logger(event)

    def test_no_exception_event_is_ignored(self):
        register, _ = _make_callback_register()
        event = self._make_job_event("scheduler-nonexistent", None)
        # Must not raise (exception is None, early return).
        register.scheduler_event_logger(event)

    def test_cancelled_callback_before_event_does_not_raise(self):
        """Registration cancelled after job runs but before the error event fires."""
        register, _ = _make_callback_register()
        wrapper = _make_wrapper(status=AppStatus.INITIALIZING)

        fired: list[str] = []

        async def cb(callback_id: str) -> None:
            fired.append(callback_id)

        # Register and cancel the callback before the error event arrives.
        with patch("domovoy.core.services.callback_register.get_main_config") as mc:
            mc.return_value.timezone = "UTC"
            cb_id = register.add_scheduler_callback(wrapper, cb, None, None)

        # Remove from the wrapper's dict (simulating cancel_all_callbacks partial run).
        # The mapping entry is still there (in __callback_to_wrapper_mappings via the
        # internal dict), but the registration is gone from wrapper.scheduler_callbacks.
        wrapper.scheduler_callbacks.pop(cb_id, None)

        # Feed an error event for this now-cancelled callback. Must NOT raise.
        event = self._make_job_event(cb_id, Exception("late error"))
        register.scheduler_event_logger(event)


# ---------------------------------------------------------------------------
# add_*_callback only registers the new callback, not all
# ---------------------------------------------------------------------------


class TestSvc24SingleCallbackRegistration:
    def test_add_event_callback_only_registers_new_one(self):
        """Registering a second event callback while RUNNING must not re-register the first."""
        register, event_listener = _make_callback_register()
        wrapper = _make_wrapper(status=AppStatus.RUNNING)

        async def cb_a() -> None:
            pass

        async def cb_b() -> None:
            pass

        register.add_event_callback(wrapper, cb_a, "event.a")
        call_count_after_first = event_listener.add_listener.call_count

        register.add_event_callback(wrapper, cb_b, "event.b")
        call_count_after_second = event_listener.add_listener.call_count

        # Each add must result in exactly one add_listener call, not a rescan.
        assert call_count_after_first == 1
        assert call_count_after_second == 2

    def test_add_webhook_callback_only_registers_new_one(self):
        register, _ = _make_callback_register()
        wrapper = _make_wrapper(status=AppStatus.RUNNING)

        async def cb(body: WebhookBody) -> None:
            pass

        # Use different paths so neither is rejected as a duplicate.
        register.add_webhook_callback(wrapper, cb, "path_a", None, returns_response=False)
        register.add_webhook_callback(wrapper, cb, "path_b", None, returns_response=False)

        # Both must be registered.
        for reg in wrapper.webhook_callbacks.values():
            assert reg.is_registered is True


# ---------------------------------------------------------------------------
# reuse_callback_id removes old APScheduler job first
# ---------------------------------------------------------------------------


class TestSvc25ReuseCallbackIdNoDuplicateJob:
    def test_reuse_nonexistent_id_raises_value_error(self):
        register, _ = _make_callback_register()
        wrapper = _make_wrapper(status=AppStatus.INITIALIZING)

        async def cb(callback_id: str) -> None:
            pass

        with pytest.raises(ValueError, match="not registered"):
            register.add_scheduler_callback(wrapper, cb, None, None, reuse_callback_id="scheduler-fake")

    def test_reuse_existing_id_replaces_registration(self):
        register, _ = _make_callback_register()
        wrapper = _make_wrapper(status=AppStatus.INITIALIZING)

        async def cb1(callback_id: str) -> None:
            pass

        async def cb2(callback_id: str) -> None:
            pass

        cb_id = register.add_scheduler_callback(wrapper, cb1, None, None)

        # Reuse the same id with a different callback — should not raise.
        new_id = register.add_scheduler_callback(wrapper, cb2, None, None, reuse_callback_id=cb_id)
        assert new_id == cb_id
        assert wrapper.scheduler_callbacks[cb_id].callback is cb2


# ---------------------------------------------------------------------------
# WebhookData exposes MultiMapping[str] for headers/query
# ---------------------------------------------------------------------------


def test_plg26_webhook_data_headers_type_is_multimapping() -> None:
    """WebhookData headers and query accept CIMultiDict (multi-value mapping)."""
    headers = CIMultiDict([("X-Repeated", "a"), ("X-Repeated", "b"), ("Content-Type", "application/json")])
    query = CIMultiDict([("tag", "x"), ("tag", "y")])
    data = WebhookData(path="/test", headers=headers, query=query, raw_body=b"{}")
    assert data.headers.getall("X-Repeated") == ["a", "b"]
    assert data.query.getall("tag") == ["x", "y"]
    assert data.headers["Content-Type"] == "application/json"


def test_plg26_raw_body_is_bytes() -> None:
    """raw_body is bytes, not str — binary payloads are not mangled."""
    data = WebhookData(
        path="/test",
        headers=CIMultiDict(),
        query=CIMultiDict(),
        raw_body=b"\xff\xfe",
    )
    assert isinstance(data.raw_body, bytes)
    assert data.raw_body == b"\xff\xfe"


# ---------------------------------------------------------------------------
# Interval.milliseconds folded into IntervalTrigger.seconds
# ---------------------------------------------------------------------------


def test_plg10_milliseconds_only_interval_creates_valid_trigger() -> None:
    """An Interval with only milliseconds must produce an IntervalTrigger without TypeError."""
    register, _ = _make_callback_register()
    wrapper = _make_wrapper(status=AppStatus.INITIALIZING)

    async def cb(callback_id: str) -> None:
        pass

    with patch("domovoy.core.services.callback_register.get_main_config") as mc:
        mc.return_value.timezone = "UTC"
        cb_id = register.add_scheduler_callback(wrapper, cb, Interval(milliseconds=500), None)

    reg = wrapper.scheduler_callbacks[cb_id]
    assert isinstance(reg.trigger, IntervalTrigger)
    # IntervalTrigger stores interval as a timedelta; 500 ms = 0.5 s
    assert abs(reg.trigger.interval.total_seconds() - 0.5) < 1e-9


def test_plg10_mixed_seconds_and_milliseconds_interval() -> None:
    """Interval(seconds=1, milliseconds=250) must give a 1.25 s trigger interval."""
    register, _ = _make_callback_register()
    wrapper = _make_wrapper(status=AppStatus.INITIALIZING)

    async def cb(callback_id: str) -> None:
        pass

    with patch("domovoy.core.services.callback_register.get_main_config") as mc:
        mc.return_value.timezone = "UTC"
        cb_id = register.add_scheduler_callback(wrapper, cb, Interval(seconds=1, milliseconds=250), None)

    reg = wrapper.scheduler_callbacks[cb_id]
    assert isinstance(reg.trigger, IntervalTrigger)
    assert abs(reg.trigger.interval.total_seconds() - 1.25) < 1e-9
