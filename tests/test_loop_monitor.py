"""Event-loop stall detection and attribution."""

from __future__ import annotations

import asyncio
import datetime
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.configuration import LoopMonitorConfig
from domovoy.core.failure_notifications import AppFailureNotifier
from domovoy.core.loop_monitor import EventLoopBlockMonitor, LoopStall
from domovoy.plugins.plugins import AppPlugin


def _make_wrapper() -> AppWrapper:
    return AppWrapper(
        config=MagicMock(),
        app_name="blocky",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="BlockyApp",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs="BlockyApp.blocky",
    )


class _BlockingPlugin(AppPlugin):
    def blocking_call(self, seconds: float) -> None:
        time.sleep(seconds)  # the bug the monitor exists to catch


async def _run_with_monitor(block: callable, *, threshold: float = 0.2) -> list[LoopStall]:  # type: ignore[valid-type]
    stalls: list[LoopStall] = []
    monitor = EventLoopBlockMonitor(threshold_seconds=threshold, on_block=stalls.append)
    monitor.start()
    try:
        await asyncio.sleep(0.15)
        block()
        # Let the heartbeat run and report.
        await asyncio.sleep(0.15)
    finally:
        monitor.stop()
    return stalls


async def test_stall_is_attributed_to_the_app_whose_code_blocked() -> None:
    wrapper = _make_wrapper()
    plugin = _BlockingPlugin("blocking", wrapper)

    stalls = await _run_with_monitor(lambda: plugin.blocking_call(0.6))

    assert len(stalls) == 1
    (stall,) = stalls
    assert stall.duration_seconds >= 0.4
    assert stall.sample is not None
    assert stall.busy is False
    assert stall.sample.wrapper is wrapper
    assert stall.sample.location is not None
    assert "blocking_call" in stall.sample.location
    assert "time.sleep(seconds)" in stall.sample.stack


class _SpinningPlugin(AppPlugin):
    def spin(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            pass


async def test_busy_loop_is_not_blamed_on_whichever_app_was_sampled() -> None:
    # Many short callbacks from different apps saturate the loop. Every sample
    # lands in different code, so no single app gets the blame.
    plugins = [_SpinningPlugin("spin", _make_wrapper()) for _ in range(2)]

    def saturate() -> None:
        end = time.monotonic() + 0.6
        while time.monotonic() < end:
            for plugin in plugins:
                plugin.spin(0.03)

    stalls = await _run_with_monitor(saturate)

    assert len(stalls) == 1
    assert stalls[0].busy is True
    assert stalls[0].sample is not None
    assert stalls[0].sample.wrapper is None


async def test_unattributed_stall_still_reported() -> None:
    stalls = await _run_with_monitor(lambda: time.sleep(0.6))

    assert len(stalls) == 1
    assert stalls[0].sample is not None
    assert stalls[0].sample.wrapper is None


async def test_no_report_without_a_stall() -> None:
    stalls = await _run_with_monitor(lambda: time.sleep(0.05))
    assert stalls == []


async def test_handler_failure_does_not_stop_monitoring() -> None:
    calls: list[LoopStall] = []

    def on_block(stall: LoopStall) -> None:
        calls.append(stall)
        raise RuntimeError("boom")

    monitor = EventLoopBlockMonitor(threshold_seconds=0.2, on_block=on_block)
    monitor.start()
    try:
        await asyncio.sleep(0.15)
        time.sleep(0.5)  # noqa: ASYNC251 - the stall is the point of the test
        await asyncio.sleep(0.15)
        time.sleep(0.5)  # noqa: ASYNC251 - the stall is the point of the test
        await asyncio.sleep(0.15)
    finally:
        monitor.stop()
    assert len(calls) == 2


def test_config_rejects_non_positive_threshold() -> None:
    with pytest.raises(ValueError, match="threshold_seconds"):
        LoopMonitorConfig(threshold_seconds=0.0).validate()


def _notifier() -> AppFailureNotifier:
    return AppFailureNotifier(
        enabled=False,  # on_app_failed off must not silence loop-block alerts
        persistent_notification=True,
        notify_service="notify.phone",
        throttle=datetime.timedelta(minutes=15),
    )


def _hass() -> MagicMock:
    hass = MagicMock()
    hass.is_connected.return_value = True
    hass.call_service = AsyncMock()
    hass.fire_event = AsyncMock()
    return hass


async def test_notification_sent_and_throttled_per_app() -> None:
    notifier = _notifier()
    hass = _hass()
    now = datetime.datetime.now(tz=datetime.UTC)

    for offset in (0, 60):
        await notifier.notify_event_loop_blocked(
            hass_core=hass,
            app_name="blocky",
            duration_seconds=3.0,
            location="apps/x.py:69 in check",
            timestamp=now + datetime.timedelta(seconds=offset),
        )

    hass.fire_event.assert_awaited_once()
    assert hass.fire_event.await_args.args[0] == "domovoy_event_loop_blocked"
    services = [(c.kwargs["domain"], c.kwargs["service"]) for c in hass.call_service.await_args_list]
    assert services == [("persistent_notification", "create"), ("notify", "phone")]
    assert "apps/x.py:69 in check" in hass.call_service.await_args_list[0].kwargs["service_data"]["message"]


async def test_notification_skipped_while_ha_disconnected_without_consuming_throttle() -> None:
    notifier = _notifier()
    hass = _hass()
    hass.is_connected.return_value = False
    await notifier.notify_event_loop_blocked(hass_core=hass, app_name="blocky", duration_seconds=1.0, location=None)
    hass.call_service.assert_not_awaited()

    hass.is_connected.return_value = True
    await notifier.notify_event_loop_blocked(hass_core=hass, app_name="blocky", duration_seconds=1.0, location=None)
    assert hass.call_service.await_count == 2
