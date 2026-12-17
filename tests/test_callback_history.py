"""Per-callback invocation history instrumentation.

Drives ``AppWrapper.instrument_app_callback`` and ``handle_exception_and_logging``
directly so the hot-path capture (success / error / skipped) and the
truncation / size-cap behaviour are all exercised against real code.
"""

from __future__ import annotations

from contextlib import ExitStack
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import pytz

from domovoy.core.app_infra import (
    AppStatus,
    AppWrapper,
    EventCallbackRegistration,
)
from domovoy.core.callback_history import (
    CallbackInvocation,
    CallbackOutcome,
    truncate_repr,
    truncate_text,
)
from domovoy.core.configuration import CallbackHistoryConfig


class _FakeConfig:
    timezone = "UTC"

    def __init__(self, callback_history: CallbackHistoryConfig | None = None) -> None:
        self.callback_history = callback_history or CallbackHistoryConfig()

    def get_timezone(self) -> Any:
        return pytz.timezone(self.timezone)

    def get_astral_location(self) -> None:
        return None


def _patch_config(cfg: _FakeConfig) -> ExitStack:
    stack = ExitStack()
    stack.enter_context(patch("domovoy.core.app_infra.get_main_config", return_value=cfg))
    return stack


def _make_wrapper(*, status: AppStatus = AppStatus.RUNNING) -> AppWrapper:
    wrapper = AppWrapper(
        config=MagicMock(),
        app_name="test_app",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=status,
        logging_config_name="test",
        app_name_for_logs="TestApp.test_app",
    )
    return wrapper


def _register_event_callback(wrapper: AppWrapper, callback_id: str = "event-1") -> None:
    wrapper.event_callbacks[callback_id] = EventCallbackRegistration(
        id=callback_id,
        callback=lambda: None,
        is_registered=True,
        events=["some_event"],
    )


# ---------------------------------------------------------------------------
# truncation helpers
# ---------------------------------------------------------------------------


def test_truncate_repr_clamps_long_values() -> None:
    out = truncate_repr("x" * 5000, 100)
    assert len(out) <= 100
    assert "truncated" in out


def test_truncate_repr_leaves_short_values() -> None:
    assert truncate_repr("hi", 100) == "'hi'"


def test_truncate_repr_survives_broken_repr() -> None:
    class Boom:
        def __repr__(self) -> str:
            raise RuntimeError("no repr for you")

    out = truncate_repr(Boom(), 100)
    assert "unrepresentable" in out


def test_truncate_text_keeps_tail() -> None:
    text = "\n".join(f"line{i}" for i in range(1000))
    out = truncate_text(text, 50)
    assert len(out) <= 50 + len("... [head truncated, 99999 chars]\n") + 10
    assert out.endswith("line999")
    assert "head truncated" in out


# ---------------------------------------------------------------------------
# success / error / skipped capture
# ---------------------------------------------------------------------------


async def test_ok_invocation_recorded() -> None:
    cfg = _FakeConfig()
    wrapper = _make_wrapper()
    _register_event_callback(wrapper)

    calls: list[tuple[Any, ...]] = []

    async def cb(*args: Any) -> None:
        calls.append(args)

    with _patch_config(cfg):
        instrumented = wrapper.instrument_app_callback(cb)
        await instrumented("event-1", "hello", {"k": "v"})

    history = wrapper.get_callback_history("event-1")
    assert len(history) == 1
    rec = history[0]
    assert rec.outcome == CallbackOutcome.OK
    assert rec.duration_ms is not None
    assert rec.exception_repr is None
    assert rec.payload is not None
    assert "hello" in rec.payload
    assert calls == [("hello", {"k": "v"})]


async def test_error_invocation_records_exception_and_traceback() -> None:
    cfg = _FakeConfig()
    wrapper = _make_wrapper()
    _register_event_callback(wrapper)

    async def cb(*_: Any) -> None:
        raise ValueError("kaboom")

    with _patch_config(cfg):
        instrumented = wrapper.instrument_app_callback(cb)
        with pytest.raises(ValueError, match="kaboom"):
            await instrumented("event-1", "payload")

    history = wrapper.get_callback_history("event-1")
    assert len(history) == 1
    rec = history[0]
    assert rec.outcome == CallbackOutcome.ERROR
    assert rec.exception_repr is not None
    assert "kaboom" in rec.exception_repr
    assert rec.traceback_tail is not None
    assert "ValueError" in rec.traceback_tail
    assert rec.duration_ms is not None


async def test_skipped_not_running_recorded_from_instrument_guard() -> None:
    cfg = _FakeConfig()
    wrapper = _make_wrapper(status=AppStatus.FINALIZING)
    _register_event_callback(wrapper)

    ran = False

    async def cb(*_: Any) -> None:
        nonlocal ran
        ran = True

    with _patch_config(cfg):
        instrumented = wrapper.instrument_app_callback(cb)
        await instrumented("event-1", "payload")

    assert ran is False
    history = wrapper.get_callback_history("event-1")
    assert len(history) == 1
    rec = history[0]
    assert rec.outcome == CallbackOutcome.SKIPPED_NOT_RUNNING
    assert rec.skip_reason is not None
    assert "finalizing" in rec.skip_reason
    assert rec.duration_ms is None


async def test_skipped_not_running_recorded_from_handle_exception_guard() -> None:
    cfg = _FakeConfig()
    wrapper = _make_wrapper(status=AppStatus.TERMINATED)
    _register_event_callback(wrapper)

    async def real_cb(_callback_id: str, _payload: str) -> None:  # pragma: no cover - must not run
        raise AssertionError("should not have been called")

    with _patch_config(cfg):
        decorated = wrapper.handle_exception_and_logging(real_cb)(real_cb)
        await decorated("event-1", "payload")

    history = wrapper.get_callback_history("event-1")
    assert len(history) == 1
    assert history[0].outcome == CallbackOutcome.SKIPPED_NOT_RUNNING


async def test_newest_first_ordering_and_limit() -> None:
    cfg = _FakeConfig()
    wrapper = _make_wrapper()
    _register_event_callback(wrapper)

    async def cb(idx: int) -> None:
        pass

    with _patch_config(cfg):
        instrumented = wrapper.instrument_app_callback(cb)
        for i in range(5):
            await instrumented("event-1", i)

    all_history = wrapper.get_callback_history("event-1")
    assert len(all_history) == 5
    # Newest first: last payload recorded should be first.
    assert "4" in (all_history[0].payload or "")
    limited = wrapper.get_callback_history("event-1", limit=2)
    assert len(limited) == 2


# ---------------------------------------------------------------------------
# config-driven behaviour: disabled, payload capture, per-callback bound, caps
# ---------------------------------------------------------------------------


async def test_disabled_captures_nothing() -> None:
    cfg = _FakeConfig(CallbackHistoryConfig(enabled=False))
    wrapper = _make_wrapper()
    _register_event_callback(wrapper)

    async def cb(*_: Any) -> None:
        pass

    with _patch_config(cfg):
        instrumented = wrapper.instrument_app_callback(cb)
        await instrumented("event-1", "hello")

    assert wrapper.get_callback_history("event-1") == []


async def test_capture_payload_false_omits_payload_but_keeps_record() -> None:
    cfg = _FakeConfig(CallbackHistoryConfig(capture_payload=False))
    wrapper = _make_wrapper()
    _register_event_callback(wrapper)

    async def cb(*_: Any) -> None:
        pass

    with _patch_config(cfg):
        instrumented = wrapper.instrument_app_callback(cb)
        await instrumented("event-1", "secret-value")

    history = wrapper.get_callback_history("event-1")
    assert len(history) == 1
    assert history[0].payload is None
    # trigger_summary (callback_id) is still present.
    assert history[0].trigger_summary is not None


async def test_payload_max_chars_truncates_record() -> None:
    cfg = _FakeConfig(CallbackHistoryConfig(payload_max_chars=40))
    wrapper = _make_wrapper()
    _register_event_callback(wrapper)

    async def cb(*_: Any) -> None:
        pass

    with _patch_config(cfg):
        instrumented = wrapper.instrument_app_callback(cb)
        await instrumented("event-1", "z" * 10000)

    history = wrapper.get_callback_history("event-1")
    assert history[0].payload is not None
    assert len(history[0].payload) <= 40


async def test_per_callback_size_bounds_history() -> None:
    cfg = _FakeConfig(CallbackHistoryConfig(per_callback_size=3))
    wrapper = _make_wrapper()
    _register_event_callback(wrapper)

    async def cb(idx: int) -> None:
        pass

    with _patch_config(cfg):
        instrumented = wrapper.instrument_app_callback(cb)
        for i in range(10):
            await instrumented("event-1", i)

    history = wrapper.get_callback_history("event-1")
    assert len(history) == 3
    # The three newest (7, 8, 9), newest first.
    assert "9" in (history[0].payload or "")


async def test_max_total_records_caps_across_callbacks() -> None:
    cfg = _FakeConfig(CallbackHistoryConfig(per_callback_size=100, max_total_records=5))
    wrapper = _make_wrapper()
    _register_event_callback(wrapper, "event-1")
    _register_event_callback(wrapper, "event-2")

    async def cb(idx: int) -> None:
        pass

    with _patch_config(cfg):
        instrumented1 = wrapper.instrument_app_callback(cb)
        instrumented2 = wrapper.instrument_app_callback(cb)
        for i in range(10):
            await instrumented1("event-1", i)
        for i in range(10):
            await instrumented2("event-2", i)

    total = len(wrapper.get_callback_history("event-1")) + len(wrapper.get_callback_history("event-2"))
    assert total <= 5


async def test_unknown_callback_id_records_nothing_and_does_not_raise() -> None:
    cfg = _FakeConfig()
    wrapper = _make_wrapper()
    # No registration for "event-missing".

    async def cb(*_: Any) -> None:
        pass

    with _patch_config(cfg):
        instrumented = wrapper.instrument_app_callback(cb)
        await instrumented("event-missing", "payload")

    assert wrapper.get_callback_history("event-missing") == []


def test_invocation_to_dict_is_serializable() -> None:
    import datetime as dt
    import json

    rec = CallbackInvocation(
        timestamp=dt.datetime(2026, 7, 2, 8, 0, tzinfo=dt.UTC),
        callback_id="event-1",
        outcome=CallbackOutcome.OK,
        duration_ms=1.5,
        trigger_summary="'event-1'",
        payload="{'args': ()}",
    )
    data = rec.to_dict()
    # History persistence relies on this being round-trippable through JSON.
    encoded = json.dumps(data)
    assert '"outcome": "ok"' in encoded
    assert data["timestamp"] == "2026-07-02T08:00:00+00:00"


# ---------------------------------------------------------------------------
# CallbackHistoryConfig.validate
# ---------------------------------------------------------------------------


def test_config_defaults_validate() -> None:
    CallbackHistoryConfig().validate()  # must not raise


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"per_callback_size": 0}, "per_callback_size"),
        ({"payload_max_chars": -1}, "payload_max_chars"),
        ({"traceback_tail_max_chars": -1}, "traceback_tail_max_chars"),
        ({"max_total_records": -1}, "max_total_records"),
    ],
)
def test_config_rejects_invalid_bounds(kwargs: dict[str, Any], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        CallbackHistoryConfig(**kwargs).validate()
