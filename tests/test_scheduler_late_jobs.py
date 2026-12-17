"""Scheduled jobs must run late rather than be silently dropped.

Regression for a production stall: after an HA restart every app re-initialized
within the same second, so `run_minutely(..., "now")` jobs shared a phase. One
app's minutely job did a blocking `socket.connect` (3s timeout) on the event
loop. APScheduler's default `misfire_grace_time` is 1s, so every other job due
in that window woke up >1s late, was classified as missed, and was skipped —
every minute, forever, with APScheduler's own warning muted. The app looked
RUNNING with a registered callback whose `nextRunAt` kept advancing.
"""

from __future__ import annotations

import asyncio
import datetime
import time
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

from apscheduler.events import EVENT_JOB_MAX_INSTANCES, EVENT_JOB_MISSED, JobExecutionEvent, JobSubmissionEvent
from apscheduler.triggers.cron import CronTrigger
import pytest

from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.callback_history import CallbackOutcome
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.service import DomovoyServiceResources


class _FakeConfig:
    timezone = "UTC"

    def get_timezone(self) -> datetime.tzinfo:
        return datetime.UTC


@pytest.fixture(autouse=True)
def _main_config() -> Iterator[None]:
    # History records stamp their timestamp from the main config.
    with patch("domovoy.core.app_infra.get_main_config", return_value=_FakeConfig()):
        yield


def _make_register() -> CallbackRegister:
    resources = DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
    )
    with patch("domovoy.core.services.callback_register.get_main_config") as mc:
        mc.return_value.timezone = "UTC"
        return CallbackRegister(resources, MagicMock())


def _make_wrapper() -> AppWrapper:
    return AppWrapper(
        config=MagicMock(),
        app_name="test_app",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs="TestApp.test_app",
    )


async def test_interval_job_runs_after_event_loop_stall() -> None:
    register = _make_register()
    wrapper = _make_wrapper()
    fired: list[float] = []

    async def cb(_callback_id: str) -> None:
        fired.append(time.monotonic())

    start = datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(milliseconds=200)
    register.add_scheduler_callback(wrapper, cb, Interval(seconds=2), start)
    register.register_all_callbacks(wrapper)
    register.start()
    try:
        await asyncio.sleep(0)
        # Block the loop through the due time and past the old 1s grace window,
        # the way a synchronous socket connect inside another app's callback does.
        time.sleep(1.5)  # noqa: ASYNC251 - the stall is the point of the test
        await asyncio.sleep(0.3)
        assert len(fired) == 1, "late job was dropped instead of run"

        # The schedule keeps going after the late run.
        await asyncio.sleep(2.2)
        assert len(fired) == 2
    finally:
        register.stop()


async def test_late_date_job_still_runs() -> None:
    register = _make_register()
    wrapper = _make_wrapper()
    fired: list[str] = []

    async def cb(callback_id: str) -> None:
        fired.append(callback_id)

    run_at = datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(milliseconds=100)
    cb_id = register.add_scheduler_callback(wrapper, cb, run_at, run_at)
    register.register_all_callbacks(wrapper)
    register.start()
    try:
        await asyncio.sleep(0)
        time.sleep(1.5)  # noqa: ASYNC251
        await asyncio.sleep(0.3)
        assert fired == [cb_id]
    finally:
        register.stop()


async def test_cron_job_without_start_is_not_added_paused() -> None:
    register = _make_register()
    wrapper = _make_wrapper()

    async def cb(_callback_id: str) -> None:
        pass

    register.start()
    try:
        cb_id = register.add_scheduler_callback(wrapper, cb, CronTrigger(hour=3, timezone="UTC"), None)
        job = wrapper.scheduler_callbacks[cb_id].job
        assert job is not None
        assert job.next_run_time is not None, "cron job was added paused"
    finally:
        register.stop()


def _registered_scheduler_callback(register: CallbackRegister, wrapper: AppWrapper) -> str:
    async def cb(_callback_id: str) -> None:
        pass

    with patch("domovoy.core.services.callback_register.get_main_config") as mc:
        mc.return_value.timezone = "UTC"
        return register.add_scheduler_callback(wrapper, cb, Interval(minutes=1), None)


def test_max_instances_skip_is_logged_and_recorded() -> None:
    register = _make_register()
    wrapper = _make_wrapper()
    wrapper.logger = MagicMock()
    cb_id = _registered_scheduler_callback(register, wrapper)

    event = JobSubmissionEvent(EVENT_JOB_MAX_INSTANCES, cb_id, "default", [datetime.datetime.now(tz=datetime.UTC)])
    register.scheduler_event_logger(event)

    wrapper.logger.warning.assert_called_once()
    history = wrapper.scheduler_callbacks[cb_id].history
    assert history is not None
    (record,) = history.recent(10)
    assert record.outcome == CallbackOutcome.SKIPPED_OVERLAP
    assert record.skip_reason is not None
    assert "still running" in record.skip_reason
    assert wrapper.scheduler_callbacks[cb_id].times_called == 0


def test_overlap_is_reported_once_per_in_flight_run() -> None:
    # A 1s poll whose run takes 30s overlaps ~30 ticks; one report is enough.
    register = _make_register()
    wrapper = _make_wrapper()
    wrapper.logger = MagicMock()
    cb_id = _registered_scheduler_callback(register, wrapper)
    registration = wrapper.scheduler_callbacks[cb_id]
    now = datetime.datetime.now(tz=datetime.UTC)

    def overlap() -> None:
        register.scheduler_event_logger(JobSubmissionEvent(EVENT_JOB_MAX_INSTANCES, cb_id, "default", [now]))

    registration.times_called = 1  # the long run is in flight
    for _ in range(30):
        overlap()
    assert wrapper.logger.warning.call_count == 1
    assert registration.history is not None
    assert len(registration.history.recent(100)) == 1

    registration.times_called = 2  # a later run overlaps again
    overlap()
    overlap()
    assert wrapper.logger.warning.call_count == 2
    assert len(registration.history.recent(100)) == 2


async def test_long_running_frequent_job_warns_once_per_run() -> None:
    register = _make_register()
    wrapper = _make_wrapper()
    wrapper.logger = MagicMock()

    async def slow_poll() -> None:
        await asyncio.sleep(0.9)

    instrumented = wrapper.instrument_app_callback(slow_poll)
    start = datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(milliseconds=100)
    cb_id = register.add_scheduler_callback(wrapper, instrumented, Interval(milliseconds=200), start)
    register.register_all_callbacks(wrapper)
    register.start()
    try:
        # Two full runs, each overlapping ~4 ticks.
        await asyncio.sleep(2.1)
    finally:
        register.stop()

    registration = wrapper.scheduler_callbacks[cb_id]
    assert registration.times_called >= 2
    overlap_warnings = [c for c in wrapper.logger.warning.call_args_list if "Skipped scheduled run" in c.args[0]]
    assert 1 <= len(overlap_warnings) <= registration.times_called


def test_missed_run_is_logged_and_recorded() -> None:
    register = _make_register()
    wrapper = _make_wrapper()
    wrapper.logger = MagicMock()
    cb_id = _registered_scheduler_callback(register, wrapper)

    event = JobExecutionEvent(EVENT_JOB_MISSED, cb_id, "default", datetime.datetime.now(tz=datetime.UTC))
    register.scheduler_event_logger(event)

    wrapper.logger.warning.assert_called_once()
    history = wrapper.scheduler_callbacks[cb_id].history
    assert history is not None
    (record,) = history.recent(10)
    assert record.outcome == CallbackOutcome.SKIPPED_MISSED


def test_skip_events_for_unknown_callback_do_not_raise() -> None:
    register = _make_register()
    now = datetime.datetime.now(tz=datetime.UTC)
    register.scheduler_event_logger(JobSubmissionEvent(EVENT_JOB_MAX_INSTANCES, "scheduler-x", "default", [now]))
    register.scheduler_event_logger(JobExecutionEvent(EVENT_JOB_MISSED, "scheduler-x", "default", now))
