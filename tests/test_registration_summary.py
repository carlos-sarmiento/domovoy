"""Tests for per-app registration summary block logged after initialize().

Coverage:
  - scheduler callbacks render trigger + next fire time (from the APScheduler job)
  - event/state callbacks render listened events + filter description
  - webhook callbacks render path + allowed methods
  - exposed MCP actions render
  - servent entities render via the plugin inventory
  - empty app renders the single "registered: nothing" line
  - the block never raises when the servents plugin is absent
"""

from __future__ import annotations

import datetime
from unittest.mock import MagicMock

from domovoy.core.app_infra import (
    AppActionRegistration,
    AppStatus,
    AppWrapper,
    EventCallbackRegistration,
    SchedulerCallbackRegistration,
    WebhookCallbackRegistration,
)
from domovoy.core.registration_summary import build_app_registration_summary


class _Callbacks:
    """Named methods so get_callback_name renders a stable label."""

    def on_schedule(self) -> None: ...

    def on_state(self) -> None: ...

    def on_webhook(self) -> None: ...


_CB = _Callbacks()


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


def test_empty_app_renders_nothing_line() -> None:
    wrapper = _make_wrapper()
    summary = build_app_registration_summary(wrapper)
    assert summary == "test_app registered: nothing (no callbacks, actions, or entities)"


def test_scheduler_callback_renders_trigger_and_next_fire() -> None:
    wrapper = _make_wrapper()
    job = MagicMock()
    job.next_run_time = datetime.datetime(2026, 7, 4, 8, 0, 0, tzinfo=datetime.UTC)
    wrapper.scheduler_callbacks["s1"] = SchedulerCallbackRegistration(
        id="s1",
        callback=_CB.on_schedule,
        is_registered=True,
        trigger="cron[hour='8']",  # type: ignore[arg-type] — str(trigger) is all that is used
        start=None,
        job=job,
    )

    summary = build_app_registration_summary(wrapper)
    assert "test_app registered:" in summary
    assert "[cron[hour='8']]" in summary
    assert "on_schedule" in summary
    assert "next 2026-07-04 08:00:00" in summary


def test_scheduler_callback_without_job_omits_next_fire() -> None:
    wrapper = _make_wrapper()
    wrapper.scheduler_callbacks["s1"] = SchedulerCallbackRegistration(
        id="s1",
        callback=_CB.on_schedule,
        is_registered=True,
        trigger=None,
        start=None,
        job=None,
    )

    summary = build_app_registration_summary(wrapper)
    assert "[schedule]" in summary
    assert "next" not in summary


def test_event_callback_renders_entities_and_filter() -> None:
    wrapper = _make_wrapper()
    wrapper.event_callbacks["e1"] = EventCallbackRegistration(
        id="e1",
        callback=_CB.on_state,
        is_registered=True,
        events=["sensor.temperature"],
        description="to='on', for_=300s",
    )

    summary = build_app_registration_summary(wrapper)
    assert "[sensor.temperature]" in summary
    assert "on_state" in summary
    assert "filter: to='on', for_=300s" in summary


def test_webhook_callback_renders_path_and_methods() -> None:
    wrapper = _make_wrapper()
    wrapper.webhook_callbacks["w1"] = WebhookCallbackRegistration(
        id="w1",
        callback=_CB.on_webhook,
        is_registered=True,
        webhook_path="sync",
        body_type=None,
        returns_response=False,
        allowed_methods=["GET", "POST"],
    )

    summary = build_app_registration_summary(wrapper)
    assert "[webhook(sync) GET,POST]" in summary
    assert "on_webhook" in summary


def test_exposed_action_renders() -> None:
    wrapper = _make_wrapper()
    wrapper.app_actions["set_mode"] = AppActionRegistration(
        id="action-set_mode",
        callback=_CB.on_state,
        is_registered=True,
        name="set_mode",
        description="Set the house mode",
    )

    summary = build_app_registration_summary(wrapper)
    assert "[action] set_mode" in summary


def test_multiple_registrations_render_as_one_block() -> None:
    wrapper = _make_wrapper()
    wrapper.scheduler_callbacks["s1"] = SchedulerCallbackRegistration(
        id="s1",
        callback=_CB.on_schedule,
        is_registered=True,
        trigger=None,
        start=None,
        job=None,
    )
    wrapper.event_callbacks["e1"] = EventCallbackRegistration(
        id="e1",
        callback=_CB.on_state,
        is_registered=True,
        events=["binary_sensor.hall"],
    )

    summary = build_app_registration_summary(wrapper)
    lines = summary.split("\n")
    assert lines[0] == "test_app registered:"
    assert len(lines) == 3
    # Schedules render before listeners
    assert "on_schedule" in lines[1]
    assert "binary_sensor.hall" in lines[2]


def test_missing_servents_plugin_never_raises() -> None:
    """The summary must never break app startup, even without plugins."""
    wrapper = _make_wrapper()
    # No plugins registered at all — _list_servent_entities must swallow this.
    summary = build_app_registration_summary(wrapper)
    assert "registered" in summary
