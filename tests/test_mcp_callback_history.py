"""MCP ``get_callback_history`` tool tests.

Exercises the tool against a real ``AppWrapper`` so the McpTools -> AppWrapper
lookup + serialization path is covered end-to-end.
"""

from __future__ import annotations

from contextlib import ExitStack
from typing import Any
from unittest.mock import MagicMock, patch

import pytz

from domovoy.core.app_infra import AppStatus, AppWrapper, EventCallbackRegistration
from domovoy.core.callback_history import CallbackOutcome
from domovoy.core.configuration import CallbackHistoryConfig
from domovoy.core.logging.ring_buffer_handler import LogEntry
from domovoy.core.services.webapi.mcp.tools import McpTools


class _FakeConfig:
    timezone = "UTC"

    def __init__(self) -> None:
        self.callback_history = CallbackHistoryConfig()

    def get_timezone(self) -> Any:
        return pytz.timezone(self.timezone)

    def get_astral_location(self) -> None:
        return None


def _empty_logs(**_: Any) -> list[LogEntry]:
    return []


def _make_wrapper() -> AppWrapper:
    return AppWrapper(
        config=MagicMock(),
        app_name="alpha",
        filepath="/apps/alpha.py",
        module_name="alpha_apps",
        class_name="AlphaApp",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs="AlphaApp.alpha",
    )


async def _record_some_invocations(wrapper: AppWrapper) -> None:
    wrapper.event_callbacks["event-1"] = EventCallbackRegistration(
        id="event-1",
        callback=lambda: None,
        is_registered=True,
        events=["ev"],
    )

    async def cb(_val: int) -> None:
        if _val == 99:
            raise ValueError("boom")

    with ExitStack() as stack:
        stack.enter_context(patch("domovoy.core.app_infra.get_main_config", return_value=_FakeConfig()))
        instrumented = wrapper.instrument_app_callback(cb)
        await instrumented("event-1", 1)
        try:
            await instrumented("event-1", 99)
        except ValueError:
            pass


def _tools_for(wrapper: AppWrapper) -> McpTools:
    async def get_apps() -> dict[str, Any]:
        return {"alpha": wrapper}

    return McpTools(get_all_apps_by_name=get_apps, get_log_entries=_empty_logs)


async def test_get_callback_history_returns_records_newest_first() -> None:
    wrapper = _make_wrapper()
    await _record_some_invocations(wrapper)
    tools = _tools_for(wrapper)

    result = await tools.get_callback_history("alpha", "event-1")
    assert result is not None
    assert result["callback_found"] is True
    assert result["count"] == 2
    # Newest first: the error invocation (val=99) is most recent.
    assert result["records"][0]["outcome"] == CallbackOutcome.ERROR.value
    assert result["records"][1]["outcome"] == CallbackOutcome.OK.value
    # Serialized shape.
    expected_keys = {
        "timestamp",
        "callback_id",
        "outcome",
        "duration_ms",
        "trigger_summary",
        "payload",
        "exception_repr",
        "traceback_tail",
        "skip_reason",
    }
    assert expected_keys <= result["records"][0].keys()


async def test_get_callback_history_respects_limit() -> None:
    wrapper = _make_wrapper()
    await _record_some_invocations(wrapper)
    tools = _tools_for(wrapper)

    result = await tools.get_callback_history("alpha", "event-1", limit=1)
    assert result is not None
    assert result["count"] == 1


async def test_get_callback_history_unknown_app_returns_none() -> None:
    wrapper = _make_wrapper()
    tools = _tools_for(wrapper)
    assert await tools.get_callback_history("nope", "event-1") is None


async def test_get_callback_history_unknown_callback_flags_not_found() -> None:
    wrapper = _make_wrapper()
    tools = _tools_for(wrapper)
    result = await tools.get_callback_history("alpha", "event-missing")
    assert result is not None
    assert result["callback_found"] is False
    assert result["records"] == []
