"""MCP app actions + generic fire_event.

Covers the security model (opt-in registration, no blanket access), the
AppWrapper action registry (register / list / invoke through the callback-history
instrumentation), param-schema validation, action cleanup on a fresh wrapper,
and the MCP tool surfaces (list_app_actions, invoke_app_action happy path /
unknown action / bad params / confirm gating, fire_event off-by-default +
config gate).
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import pytz

from domovoy.core.app_infra import AppActionRegistration, AppStatus, AppWrapper
from domovoy.core.callback_history import CallbackOutcome
from domovoy.core.configuration import CallbackHistoryConfig
from domovoy.core.errors import DomovoyError
from domovoy.core.mcp_actions import (
    AppActionError,
    build_params_from_dataclass,
    dataclass_to_json_schema,
)
from domovoy.core.services.webapi.mcp.server import FIRE_EVENT_TOOL, TOOLS, _dispatch, _tools_for
from domovoy.core.services.webapi.mcp.tools import McpTools


class _FakeConfig:
    timezone = "UTC"

    def __init__(self, callback_history: CallbackHistoryConfig | None = None) -> None:
        self.callback_history = callback_history or CallbackHistoryConfig()

    def get_timezone(self) -> Any:
        return pytz.timezone(self.timezone)

    def get_astral_location(self) -> None:
        return None


def _patch_config(cfg: _FakeConfig | None = None) -> ExitStack:
    stack = ExitStack()
    stack.enter_context(patch("domovoy.core.app_infra.get_main_config", return_value=cfg or _FakeConfig()))
    return stack


def _make_wrapper(*, status: AppStatus = AppStatus.RUNNING, app_name: str = "house") -> AppWrapper:
    return AppWrapper(
        config=MagicMock(),
        app_name=app_name,
        filepath="/test/path.py",
        module_name="test_module",
        class_name="HouseModes",
        status=status,
        logging_config_name="test",
        app_name_for_logs=f"HouseModes.{app_name}",
    )


@dataclass
class _SetModeParams:
    mode: str
    minutes: int = 0


# ---------------------------------------------------------------------------
# schema generation
# ---------------------------------------------------------------------------


def test_dataclass_to_json_schema_required_and_defaults() -> None:
    schema = dataclass_to_json_schema(_SetModeParams)
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert schema["properties"]["mode"] == {"type": "string"}
    assert schema["properties"]["minutes"] == {"type": "integer"}
    # mode is required (no default); minutes has a default so it is not.
    assert schema["required"] == ["mode"]


def test_build_params_rejects_unknown_keys() -> None:
    with pytest.raises(AppActionError) as excinfo:
        build_params_from_dataclass(_SetModeParams, {"mode": "away", "bogus": 1})
    assert excinfo.value.code == "invalid_params"
    assert "bogus" in excinfo.value.message


def test_build_params_missing_required() -> None:
    with pytest.raises(AppActionError) as excinfo:
        build_params_from_dataclass(_SetModeParams, {"minutes": 5})
    assert excinfo.value.code == "invalid_params"


# ---------------------------------------------------------------------------
# AppWrapper action registry
# ---------------------------------------------------------------------------


def test_register_and_list_actions() -> None:
    wrapper = _make_wrapper()

    async def _set_mode(*, params: _SetModeParams) -> str:
        return f"mode={params.mode}"

    wrapper.register_action("set_house_mode", _set_mode, description="Set mode", params=_SetModeParams)
    regs = wrapper.list_action_registrations()
    assert len(regs) == 1
    reg = regs[0]
    assert isinstance(reg, AppActionRegistration)
    assert reg.name == "set_house_mode"
    assert reg.to_dict()["params_schema"]["required"] == ["mode"]


def test_duplicate_action_name_rejected() -> None:
    wrapper = _make_wrapper()
    wrapper.register_action("a", lambda: None, description="x")
    with pytest.raises(DomovoyError, match="already registered"):
        wrapper.register_action("a", lambda: None, description="y")


def test_empty_action_name_rejected() -> None:
    wrapper = _make_wrapper()
    with pytest.raises(DomovoyError):
        wrapper.register_action("  ", lambda: None, description="x")


async def test_invoke_action_happy_path_and_history() -> None:
    with _patch_config():
        wrapper = _make_wrapper()
        calls: list[str] = []

        async def _set_mode(*, params: _SetModeParams) -> str:
            calls.append(params.mode)
            return f"House mode set to {params.mode}"

        wrapper.register_action("set_house_mode", _set_mode, description="Set", params=_SetModeParams)
        result = await wrapper.invoke_action("set_house_mode", {"mode": "away"})

        assert result == "House mode set to away"
        assert calls == ["away"]

        # Callback-history instrumentation attached to the action registration.
        reg = wrapper.app_actions["set_house_mode"]
        assert reg.times_called == 1
        history = wrapper.get_callback_history(reg.id)
        assert len(history) == 1
        assert history[0].outcome == CallbackOutcome.OK


async def test_invoke_unknown_action_raises() -> None:
    with _patch_config():
        wrapper = _make_wrapper()
        with pytest.raises(AppActionError) as excinfo:
            await wrapper.invoke_action("nope", {})
        assert excinfo.value.code == "unknown_action"


async def test_invoke_action_bad_params_raises_before_callback() -> None:
    with _patch_config():
        wrapper = _make_wrapper()
        ran = False

        async def _set_mode(*, params: _SetModeParams) -> str:
            nonlocal ran
            ran = True
            return params.mode

        wrapper.register_action("set", _set_mode, description="x", params=_SetModeParams)
        with pytest.raises(AppActionError) as excinfo:
            await wrapper.invoke_action("set", {"mode": "away", "bogus": 1})
        assert excinfo.value.code == "invalid_params"
        assert ran is False


async def test_invoke_action_body_error_recorded_and_reraised() -> None:
    with _patch_config():
        wrapper = _make_wrapper()

        async def _boom() -> None:
            raise RuntimeError("kaboom")

        wrapper.register_action("boom", _boom, description="x")
        with pytest.raises(RuntimeError):
            await wrapper.invoke_action("boom", {})

        reg = wrapper.app_actions["boom"]
        history = wrapper.get_callback_history(reg.id)
        assert history[-1].outcome == CallbackOutcome.ERROR
        assert reg.last_error_datetime is not None


async def test_invoke_action_skipped_when_not_running() -> None:
    with _patch_config():
        wrapper = _make_wrapper(status=AppStatus.FAILED)

        async def _noop() -> None:
            return None

        wrapper.register_action("noop", _noop, description="x")
        # handle_exception_and_logging returns without running; instrument's own
        # guard records skipped. Either way the callback never runs.
        await wrapper.invoke_action("noop", {})
        reg = wrapper.app_actions["noop"]
        history = wrapper.get_callback_history(reg.id)
        assert history[-1].outcome == CallbackOutcome.SKIPPED_NOT_RUNNING


def test_actions_cleared_on_fresh_wrapper() -> None:
    # A hot reload builds a brand-new AppWrapper, so actions never leak across
    # reloads. Two wrappers for the same app_name do not share action state.
    w1 = _make_wrapper()
    w1.register_action("a", lambda: None, description="x")
    assert len(w1.list_action_registrations()) == 1
    w2 = _make_wrapper()
    assert w2.list_action_registrations() == []


# ---------------------------------------------------------------------------
# MCP tool surface
# ---------------------------------------------------------------------------


def _tools_with_apps(
    apps: dict[str, AppWrapper], *, allow_fire_event: bool = False, fire_calls: list | None = None
) -> McpTools:
    async def _get_apps() -> dict[str, AppWrapper]:
        return apps

    async def _fire(event: str, data: dict[str, Any]) -> None:
        if fire_calls is not None:
            fire_calls.append((event, data))

    return McpTools(
        get_all_apps_by_name=_get_apps,
        get_log_entries=lambda **_: [],
        fire_event_callable=_fire if allow_fire_event else None,
        allow_fire_event=allow_fire_event,
    )


def test_action_tools_in_catalog() -> None:
    names = {t.name for t in TOOLS}
    assert "list_app_actions" in names
    assert "invoke_app_action" in names


def test_fire_event_tool_gated_out_by_default() -> None:
    tools = _tools_with_apps({})
    catalog = {t.name for t in _tools_for(tools)}
    assert "fire_event" not in catalog


def test_fire_event_tool_shown_when_enabled() -> None:
    tools = _tools_with_apps({}, allow_fire_event=True)
    catalog = {t.name for t in _tools_for(tools)}
    assert "fire_event" in catalog
    assert FIRE_EVENT_TOOL.name == "fire_event"


async def test_list_app_actions_tool() -> None:
    with _patch_config():
        wrapper = _make_wrapper()
        wrapper.register_action("set_house_mode", lambda: None, description="Set", params=_SetModeParams)
        tools = _tools_with_apps({"house": wrapper})

        result = await _dispatch(tools, "list_app_actions", {})
        payload = json.loads(result[0].text)
        assert payload["count"] == 1
        assert payload["actions"][0]["app_name"] == "house"
        assert payload["actions"][0]["name"] == "set_house_mode"


async def test_invoke_app_action_requires_confirm() -> None:
    with _patch_config():
        wrapper = _make_wrapper()
        ran = False

        async def _set(*, params: _SetModeParams) -> str:
            nonlocal ran
            ran = True
            return params.mode

        wrapper.register_action("set", _set, description="x", params=_SetModeParams)
        tools = _tools_with_apps({"house": wrapper})

        result = await _dispatch(
            tools, "invoke_app_action", {"app_name": "house", "action": "set", "args": {"mode": "away"}}
        )
        payload = json.loads(result[0].text)
        assert payload["success"] is False
        assert "confirm" in payload["message"]
        assert ran is False


async def test_invoke_app_action_happy_path() -> None:
    with _patch_config():
        wrapper = _make_wrapper()

        async def _set(*, params: _SetModeParams) -> str:
            return f"House mode set to {params.mode}"

        wrapper.register_action("set", _set, description="x", params=_SetModeParams)
        tools = _tools_with_apps({"house": wrapper})

        result = await _dispatch(
            tools,
            "invoke_app_action",
            {"app_name": "house", "action": "set", "args": {"mode": "away"}, "confirm": True},
        )
        payload = json.loads(result[0].text)
        assert payload["success"] is True
        assert payload["result"] == "House mode set to away"


async def test_invoke_app_action_unknown_app() -> None:
    with _patch_config():
        tools = _tools_with_apps({})
        result = await _dispatch(
            tools,
            "invoke_app_action",
            {"app_name": "nope", "action": "x", "confirm": True},
        )
        payload = json.loads(result[0].text)
        assert payload["success"] is False
        assert payload["code"] == "unknown_app"


async def test_invoke_app_action_unknown_action() -> None:
    with _patch_config():
        wrapper = _make_wrapper()
        tools = _tools_with_apps({"house": wrapper})
        result = await _dispatch(
            tools,
            "invoke_app_action",
            {"app_name": "house", "action": "nope", "confirm": True},
        )
        payload = json.loads(result[0].text)
        assert payload["success"] is False
        assert payload["code"] == "unknown_action"


async def test_invoke_app_action_invalid_params() -> None:
    with _patch_config():
        wrapper = _make_wrapper()

        async def _set(*, params: _SetModeParams) -> None:  # noqa: ARG001
            return None

        wrapper.register_action("set", _set, description="x", params=_SetModeParams)
        tools = _tools_with_apps({"house": wrapper})
        result = await _dispatch(
            tools,
            "invoke_app_action",
            {"app_name": "house", "action": "set", "args": {"bogus": 1}, "confirm": True},
        )
        payload = json.loads(result[0].text)
        assert payload["success"] is False
        assert payload["code"] == "invalid_params"


async def test_invoke_app_action_body_error_structured() -> None:
    with _patch_config():
        wrapper = _make_wrapper()

        async def _boom() -> None:
            raise RuntimeError("kaboom")

        wrapper.register_action("boom", _boom, description="x")
        tools = _tools_with_apps({"house": wrapper})
        result = await _dispatch(
            tools,
            "invoke_app_action",
            {"app_name": "house", "action": "boom", "confirm": True},
        )
        payload = json.loads(result[0].text)
        assert payload["success"] is False
        assert payload["code"] == "action_error"
        assert "kaboom" in payload["error"]


# ---------------------------------------------------------------------------
# fire_event tool
# ---------------------------------------------------------------------------


async def test_fire_event_disabled_by_default() -> None:
    tools = _tools_with_apps({})
    result = await _dispatch(tools, "fire_event", {"event": "x", "confirm": True})
    payload = json.loads(result[0].text)
    assert payload["success"] is False
    assert "disabled" in payload["message"]


async def test_fire_event_requires_confirm_when_enabled() -> None:
    calls: list = []
    tools = _tools_with_apps({}, allow_fire_event=True, fire_calls=calls)
    result = await _dispatch(tools, "fire_event", {"event": "x"})
    payload = json.loads(result[0].text)
    assert payload["success"] is False
    assert "confirm" in payload["message"]
    assert calls == []


async def test_fire_event_fires_when_enabled_and_confirmed() -> None:
    calls: list = []
    tools = _tools_with_apps({}, allow_fire_event=True, fire_calls=calls)
    result = await _dispatch(
        tools,
        "fire_event",
        {"event": "goodnight", "data": {"who": "carlos"}, "confirm": True},
    )
    payload = json.loads(result[0].text)
    assert payload["success"] is True
    assert calls == [("goodnight", {"who": "carlos"})]
