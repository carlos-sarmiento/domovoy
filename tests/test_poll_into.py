"""Tests for Scheduled API polling into entities (``poll_into``).

Covers:
- PollErrorPolicy defaults/custom values.
- poll_into registers a run_every timer and returns its cancellable id.
- Successful poll fetches via the http plugin and writes to the entity.
- ``into=`` is forwarded to get_json (typed parse) and the parsed payload
  flows through ``extract``.
- ``extract`` is applied; ``extract=None`` writes the raw payload.
- Consecutive failures below the threshold do NOT mark unavailable.
- Reaching the threshold marks unavailable exactly once per failure streak.
- Recovery: a success after failures writes state again (restoring
  availability) and resets the failure streak.
- set_unavailable itself failing is swallowed (never crashes the app) and
  retried on the next failing cycle.
- Request kwargs (bearer/headers/params/timeout/retries) are forwarded.
- Invalid interval raises DomovoySchedulerError at registration.
- E2E with a real scheduler: polling fires repeatedly and cancel stops it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from serde import deserialize

from domovoy.applications.types import Interval, Retry
from domovoy.core.errors import DomovoySchedulerError
from domovoy.plugins.callbacks import CallbacksPlugin
from domovoy.plugins.callbacks.poll_into import DEFAULT_POLL_ERROR_POLICY, PollErrorPolicy


@deserialize
@dataclass
class PriceResponse:
    cents_per_kwh: float


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class FakeEntity:
    """Minimal ServEnt-entity stand-in implementing the PollTarget protocol."""

    def __init__(self) -> None:
        self.set_to_calls: list[Any] = []
        self.unavailable_calls: int = 0
        self.available: bool = True
        self.set_unavailable_error: Exception | None = None

    async def set_to(self, state: Any, attributes: dict[str, object] | None = None) -> None:
        self.set_to_calls.append(state)
        self.available = True  # a state write restores availability

    async def set_unavailable(self) -> None:
        if self.set_unavailable_error is not None:
            raise self.set_unavailable_error
        self.unavailable_calls += 1
        self.available = False


def _make_plugin(mock_http: Any) -> tuple[CallbacksPlugin, MagicMock, MagicMock]:
    """Return a CallbacksPlugin with a mocked register + http plugin.

    The mocked register captures the timer callback passed to
    ``add_scheduler_callback`` so tests can drive poll cycles directly and
    deterministically (no sleeps).
    """
    from domovoy.core.services.callback_register import CallbackRegister
    from domovoy.plugins import hass as hass_module
    from domovoy.plugins.http import HttpPlugin

    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()

    def _instrument(fn: Any) -> Any:
        async def _instrumented(_callback_id: Any, *a: Any, **kw: Any) -> None:
            result = fn(*a, **kw)
            if asyncio.iscoroutine(result):
                await result

        return _instrumented

    wrapper.instrument_app_callback.side_effect = _instrument
    wrapper.handle_exception_and_logging.side_effect = lambda _cb: lambda fn: fn
    wrapper.record_skipped_filtered = MagicMock()

    def _get_plugin(cls: type) -> Any:
        if cls is HttpPlugin:
            return mock_http
        if cls is hass_module.HassPlugin:
            return None
        return None

    wrapper.get_plugin.side_effect = _get_plugin

    mock_register = MagicMock(spec=CallbackRegister)
    mock_register.add_scheduler_callback.return_value = "scheduler-poll-1"

    plugin = CallbacksPlugin("callbacks", wrapper, mock_register)
    plugin.prepare()
    return plugin, mock_register, wrapper


def _extract_timer_callback(mock_register: MagicMock) -> Any:
    """Return the timer callback registered with add_scheduler_callback."""
    assert mock_register.add_scheduler_callback.called
    return mock_register.add_scheduler_callback.call_args[0][1]


def _register_poll(plugin: CallbacksPlugin, mock_register: MagicMock, **kwargs: Any) -> Any:
    """Register a poll_into with UTC config patched; return the poll fn."""
    with patch("domovoy.plugins.callbacks.get_main_config") as mock_cfg:
        mock_cfg.return_value.timezone = "UTC"
        callback_id = plugin.poll_into(**kwargs)
    assert callback_id == "scheduler-poll-1"
    return _extract_timer_callback(mock_register)


# ---------------------------------------------------------------------------
# PollErrorPolicy
# ---------------------------------------------------------------------------


class TestPollErrorPolicy:
    def test_defaults(self) -> None:
        policy = PollErrorPolicy()
        assert policy.mark_unavailable_after == 3

    def test_custom(self) -> None:
        policy = PollErrorPolicy(mark_unavailable_after=5)
        assert policy.mark_unavailable_after == 5

    def test_frozen(self) -> None:
        policy = PollErrorPolicy()
        with pytest.raises(Exception):  # noqa: B017, PT011 - dataclasses.FrozenInstanceError
            policy.mark_unavailable_after = 10  # type: ignore[misc]

    def test_module_default_singleton(self) -> None:
        assert PollErrorPolicy() == DEFAULT_POLL_ERROR_POLICY


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


class TestPollIntoRegistration:
    def test_returns_scheduler_callback_id(self) -> None:
        mock_http = MagicMock()
        plugin, mock_register, _ = _make_plugin(mock_http)

        with patch("domovoy.plugins.callbacks.get_main_config") as mock_cfg:
            mock_cfg.return_value.timezone = "UTC"
            callback_id = plugin.poll_into(
                url="https://api.example.com/price",
                target=FakeEntity(),
                every=Interval(minutes=15),
            )

        assert callback_id == "scheduler-poll-1"
        mock_register.add_scheduler_callback.assert_called_once()
        # Interval is forwarded to the scheduler.
        trigger = mock_register.add_scheduler_callback.call_args[0][2]
        assert trigger == Interval(minutes=15)

    def test_invalid_interval_raises(self) -> None:
        mock_http = MagicMock()
        plugin, _, _ = _make_plugin(mock_http)

        with patch("domovoy.plugins.callbacks.get_main_config") as mock_cfg:
            mock_cfg.return_value.timezone = "UTC"
            with pytest.raises(DomovoySchedulerError):
                plugin.poll_into(
                    url="https://api.example.com/price",
                    target=FakeEntity(),
                    every=Interval(),
                )

    def test_string_interval_accepted(self) -> None:
        mock_http = MagicMock()
        plugin, mock_register, _ = _make_plugin(mock_http)

        with patch("domovoy.plugins.callbacks.get_main_config") as mock_cfg:
            mock_cfg.return_value.timezone = "UTC"
            plugin.poll_into(
                url="https://api.example.com/price",
                target=FakeEntity(),
                every="15m",
            )

        trigger = mock_register.add_scheduler_callback.call_args[0][2]
        assert trigger == Interval(minutes=15)


# ---------------------------------------------------------------------------
# Successful polling
# ---------------------------------------------------------------------------


class TestPollIntoSuccess:
    async def test_successful_poll_updates_entity(self) -> None:
        mock_http = MagicMock()
        mock_http.get_json = AsyncMock(return_value=PriceResponse(cents_per_kwh=15.5))
        entity = FakeEntity()
        plugin, mock_register, _ = _make_plugin(mock_http)

        poll = _register_poll(
            plugin,
            mock_register,
            url="https://api.example.com/price",
            into=PriceResponse,
            extract=lambda p: p.cents_per_kwh,
            target=entity,
            every=Interval(minutes=15),
        )

        await poll("scheduler-poll-1")

        assert entity.set_to_calls == [15.5]
        assert entity.available is True

    async def test_typed_into_forwarded_to_get_json(self) -> None:
        mock_http = MagicMock()
        mock_http.get_json = AsyncMock(return_value=PriceResponse(cents_per_kwh=12.5))
        entity = FakeEntity()
        plugin, mock_register, _ = _make_plugin(mock_http)

        poll = _register_poll(
            plugin,
            mock_register,
            url="https://api.example.com/price",
            into=PriceResponse,
            extract=lambda p: p.cents_per_kwh,
            target=entity,
            every=Interval(minutes=1),
        )
        await poll("scheduler-poll-1")

        call = mock_http.get_json.call_args
        assert call.args == ("https://api.example.com/price",)
        assert call.kwargs["into"] is PriceResponse
        assert entity.set_to_calls == [12.5]

    async def test_extract_applied_to_payload(self) -> None:
        mock_http = MagicMock()
        mock_http.get_json = AsyncMock(return_value=PriceResponse(cents_per_kwh=20.0))
        entity = FakeEntity()
        plugin, mock_register, _ = _make_plugin(mock_http)

        poll = _register_poll(
            plugin,
            mock_register,
            url="https://api.example.com/price",
            into=PriceResponse,
            extract=lambda p: p.cents_per_kwh * 2,
            target=entity,
            every=Interval(minutes=1),
        )
        await poll("scheduler-poll-1")

        assert entity.set_to_calls == [40.0]

    async def test_no_extract_writes_raw_payload(self) -> None:
        mock_http = MagicMock()
        mock_http.get_json = AsyncMock(return_value=42)
        entity = FakeEntity()
        plugin, mock_register, _ = _make_plugin(mock_http)

        poll = _register_poll(
            plugin,
            mock_register,
            url="https://api.example.com/value",
            target=entity,
            every=Interval(minutes=1),
        )
        await poll("scheduler-poll-1")

        assert entity.set_to_calls == [42]

    async def test_request_kwargs_forwarded(self) -> None:
        mock_http = MagicMock()
        mock_http.get_json = AsyncMock(return_value=1)
        entity = FakeEntity()
        plugin, mock_register, _ = _make_plugin(mock_http)

        retries = Retry(attempts=3, backoff=Interval(seconds=2))
        timeout = Interval(seconds=10)
        poll = _register_poll(
            plugin,
            mock_register,
            url="https://api.example.com/value",
            target=entity,
            every=Interval(minutes=1),
            bearer="token-123",
            headers={"X-Custom": "1"},
            params={"q": "now"},
            timeout=timeout,
            retries=retries,
        )
        await poll("scheduler-poll-1")

        kwargs = mock_http.get_json.call_args.kwargs
        assert kwargs["bearer"] == "token-123"
        assert kwargs["headers"] == {"X-Custom": "1"}
        assert kwargs["params"] == {"q": "now"}
        assert kwargs["timeout"] is timeout
        assert kwargs["retries"] is retries


# ---------------------------------------------------------------------------
# Failure counting and availability
# ---------------------------------------------------------------------------


class TestPollIntoFailures:
    async def test_failures_below_threshold_do_not_mark_unavailable(self) -> None:
        mock_http = MagicMock()
        mock_http.get_json = AsyncMock(side_effect=Exception("boom"))
        entity = FakeEntity()
        plugin, mock_register, _ = _make_plugin(mock_http)

        poll = _register_poll(
            plugin,
            mock_register,
            url="https://api.example.com/price",
            target=entity,
            every=Interval(minutes=1),
            on_error=PollErrorPolicy(mark_unavailable_after=3),
        )

        await poll("scheduler-poll-1")
        await poll("scheduler-poll-1")

        assert entity.unavailable_calls == 0
        assert entity.set_to_calls == []

    async def test_unavailable_after_threshold(self) -> None:
        mock_http = MagicMock()
        mock_http.get_json = AsyncMock(side_effect=Exception("boom"))
        entity = FakeEntity()
        plugin, mock_register, _ = _make_plugin(mock_http)

        poll = _register_poll(
            plugin,
            mock_register,
            url="https://api.example.com/price",
            target=entity,
            every=Interval(minutes=1),
            on_error=PollErrorPolicy(mark_unavailable_after=3),
        )

        for _ in range(3):
            await poll("scheduler-poll-1")

        assert entity.unavailable_calls == 1
        assert entity.available is False

    async def test_unavailable_marked_once_per_streak(self) -> None:
        """Failures past the threshold do not re-issue set_unavailable."""
        mock_http = MagicMock()
        mock_http.get_json = AsyncMock(side_effect=Exception("boom"))
        entity = FakeEntity()
        plugin, mock_register, _ = _make_plugin(mock_http)

        poll = _register_poll(
            plugin,
            mock_register,
            url="https://api.example.com/price",
            target=entity,
            every=Interval(minutes=1),
            on_error=PollErrorPolicy(mark_unavailable_after=2),
        )

        for _ in range(5):
            await poll("scheduler-poll-1")

        assert entity.unavailable_calls == 1

    async def test_recovery_restores_availability_and_resets_streak(self) -> None:
        mock_http = MagicMock()
        mock_http.get_json = AsyncMock(
            side_effect=[
                Exception("down"),
                Exception("down"),
                PriceResponse(cents_per_kwh=10.0),  # recovery
                Exception("down"),  # new streak: 1 failure only, below threshold
            ],
        )
        entity = FakeEntity()
        plugin, mock_register, _ = _make_plugin(mock_http)

        poll = _register_poll(
            plugin,
            mock_register,
            url="https://api.example.com/price",
            into=PriceResponse,
            extract=lambda p: p.cents_per_kwh,
            target=entity,
            every=Interval(minutes=1),
            on_error=PollErrorPolicy(mark_unavailable_after=2),
        )

        await poll("scheduler-poll-1")  # failure 1
        await poll("scheduler-poll-1")  # failure 2 -> unavailable
        assert entity.available is False
        assert entity.unavailable_calls == 1

        await poll("scheduler-poll-1")  # success -> set_to restores availability
        assert entity.set_to_calls == [10.0]
        assert entity.available is True

        await poll("scheduler-poll-1")  # single failure of a NEW streak
        assert entity.unavailable_calls == 1  # threshold=2 not reached again
        assert entity.available is True

    async def test_extract_error_counts_as_failure(self) -> None:
        mock_http = MagicMock()
        mock_http.get_json = AsyncMock(return_value=PriceResponse(cents_per_kwh=1.0))
        entity = FakeEntity()
        plugin, mock_register, _ = _make_plugin(mock_http)

        def bad_extract(_p: PriceResponse) -> float:
            msg = "extract blew up"
            raise ValueError(msg)

        poll = _register_poll(
            plugin,
            mock_register,
            url="https://api.example.com/price",
            into=PriceResponse,
            extract=bad_extract,
            target=entity,
            every=Interval(minutes=1),
            on_error=PollErrorPolicy(mark_unavailable_after=1),
        )
        await poll("scheduler-poll-1")

        assert entity.set_to_calls == []
        assert entity.unavailable_calls == 1

    async def test_set_to_error_counts_as_failure(self) -> None:
        mock_http = MagicMock()
        mock_http.get_json = AsyncMock(return_value=5)
        entity = FakeEntity()
        plugin, mock_register, _ = _make_plugin(mock_http)

        original_set_to = entity.set_to

        async def failing_set_to(state: Any, attributes: dict[str, object] | None = None) -> None:
            msg = "HA write failed"
            raise RuntimeError(msg)

        entity.set_to = failing_set_to  # type: ignore[method-assign]

        poll = _register_poll(
            plugin,
            mock_register,
            url="https://api.example.com/value",
            target=entity,
            every=Interval(minutes=1),
            on_error=PollErrorPolicy(mark_unavailable_after=1),
        )
        await poll("scheduler-poll-1")

        assert entity.unavailable_calls == 1
        entity.set_to = original_set_to  # type: ignore[method-assign]

    async def test_set_unavailable_error_is_swallowed_and_retried(self) -> None:
        """set_unavailable failing (e.g. HA down) never crashes; retried next cycle."""
        mock_http = MagicMock()
        mock_http.get_json = AsyncMock(side_effect=Exception("boom"))
        entity = FakeEntity()
        entity.set_unavailable_error = RuntimeError("HA disconnected")
        plugin, mock_register, wrapper = _make_plugin(mock_http)

        poll = _register_poll(
            plugin,
            mock_register,
            url="https://api.example.com/price",
            target=entity,
            every=Interval(minutes=1),
            on_error=PollErrorPolicy(mark_unavailable_after=1),
        )

        await poll("scheduler-poll-1")  # set_unavailable raises; swallowed
        assert entity.unavailable_calls == 0
        assert wrapper.logger.warning.called

        entity.set_unavailable_error = None
        await poll("scheduler-poll-1")  # retried on the next failing cycle
        assert entity.unavailable_calls == 1

    async def test_threshold_below_one_clamped(self) -> None:
        mock_http = MagicMock()
        mock_http.get_json = AsyncMock(side_effect=Exception("boom"))
        entity = FakeEntity()
        plugin, mock_register, _ = _make_plugin(mock_http)

        poll = _register_poll(
            plugin,
            mock_register,
            url="https://api.example.com/price",
            target=entity,
            every=Interval(minutes=1),
            on_error=PollErrorPolicy(mark_unavailable_after=0),
        )
        await poll("scheduler-poll-1")

        assert entity.unavailable_calls == 1  # clamped to 1, not marked pre-emptively


# ---------------------------------------------------------------------------
# End-to-end with a real scheduler (firing + cancellation)
# ---------------------------------------------------------------------------


class _FakeConfig:
    def __init__(self, timezone: str) -> None:
        self.timezone = timezone

    def get_timezone(self):  # noqa: ANN201 - mirrors MainConfig.get_timezone
        import pytz  # noqa: PLC0415

        return pytz.timezone(self.timezone)

    def get_astral_location(self) -> None:
        return None


def _patch_config(timezone: str) -> list[Any]:
    cfg = _FakeConfig(timezone)
    return [
        patch("domovoy.plugins.callbacks.get_main_config", return_value=cfg),
        patch("domovoy.core.utils.get_main_config", return_value=cfg),
        patch("domovoy.core.services.callback_register.get_main_config", return_value=cfg),
        patch("domovoy.core.app_infra.get_main_config", return_value=cfg),
    ]


class TestPollIntoE2E:
    async def test_polls_repeatedly_and_cancel_stops_polling(self) -> None:
        from domovoy.core.app_infra import AppStatus, AppWrapper
        from domovoy.core.services.callback_register import CallbackRegister
        from domovoy.core.services.service import DomovoyServiceResources
        from domovoy.plugins.http import HttpPlugin

        patchers = _patch_config("UTC")
        for p in patchers:
            p.start()
        try:
            resources = DomovoyServiceResources(
                start_dependent_apps_callback=AsyncMock(),
                stop_dependent_apps_callback=AsyncMock(),
                get_all_apps_by_name=AsyncMock(return_value={}),
            )
            register = CallbackRegister(resources, MagicMock())
            register.start()

            wrapper = AppWrapper(
                config=MagicMock(),
                app_name="test_app",
                filepath="/test/path.py",
                module_name="test_module",
                class_name="TestApp",
                status=AppStatus.RUNNING,
                logging_config_name="test",
                app_name_for_logs="TestApp.test_app",
            )

            # A real HttpPlugin instance (so register_plugin keys it by its
            # actual type) with get_json stubbed out on the instance.
            http_plugin = HttpPlugin("http", wrapper, MagicMock())
            polled = asyncio.Event()
            poll_count = 0

            async def fake_get_json(*_args: Any, **_kwargs: Any) -> int:
                nonlocal poll_count
                poll_count += 1
                if poll_count >= 2:
                    polled.set()
                return poll_count

            http_plugin.get_json = fake_get_json  # type: ignore[method-assign]
            wrapper.register_plugin(http_plugin, "http")

            plugin = CallbacksPlugin("callbacks", wrapper, register)
            plugin.prepare()

            entity = FakeEntity()
            callback_id = plugin.poll_into(
                url="https://api.example.com/value",
                target=entity,
                every=Interval(milliseconds=50),
            )
            assert callback_id in wrapper.scheduler_callbacks

            # The poll fires repeatedly and the entity is updated.
            await asyncio.wait_for(polled.wait(), timeout=5.0)
            assert poll_count >= 2
            assert entity.set_to_calls  # values were written

            # Cancel stops polling.
            plugin.cancel_callback(callback_id)
            assert callback_id not in wrapper.scheduler_callbacks
            count_after_cancel = poll_count
            await asyncio.sleep(0.25)
            assert poll_count == count_after_cancel

            register.stop()
        finally:
            for p in patchers:
                p.stop()
