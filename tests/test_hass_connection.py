"""Regression tests for the WebSocket connection state machine (api.py)."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from domovoy.plugins.hass.api import (
    _MAX_FRAME_SIZE,
    _PING_INTERVAL,
    _PING_TIMEOUT,
    HassWebsocketApi,
)
from domovoy.plugins.hass.exceptions import HassApiConnectionError


def make_api(uri: str = "ws://localhost:8123") -> HassWebsocketApi:
    return HassWebsocketApi(
        uri=uri,
        access_token="test_token",
        connection_state_callback=AsyncMock(),
    )


# --- mutable state is per-instance, not shared class state ---


def test_mutable_state_is_per_instance() -> None:
    a = make_api()
    b = make_api()

    # Advance one instance's op id and confirm the other is unaffected.
    a._HassWebsocketApi__current_op_id = 99  # type: ignore[attr-defined]
    assert b._HassWebsocketApi__current_op_id == 2  # type: ignore[attr-defined]

    a._HassWebsocketApi__in_flight_ops[1] = ("x", None)  # type: ignore[attr-defined]
    assert b._HassWebsocketApi__in_flight_ops == {}  # type: ignore[attr-defined]

    a._HassWebsocketApi__event_callbacks[1] = None  # type: ignore[attr-defined]
    assert b._HassWebsocketApi__event_callbacks == {}  # type: ignore[attr-defined]


# --- connect uses ping timeout and a bounded frame size ---


def test_connect_uses_ping_timeout_and_bounded_max_size() -> None:
    api = make_api()
    with patch("domovoy.plugins.hass.api.connect") as connect_mock:
        api._HassWebsocketApi__connect_to_ha()  # type: ignore[attr-defined]

    connect_mock.assert_called_once()
    kwargs = connect_mock.call_args.kwargs
    assert kwargs["ping_timeout"] == _PING_TIMEOUT
    assert kwargs["ping_interval"] == _PING_INTERVAL
    assert kwargs["ping_timeout"] is not None
    assert kwargs["max_size"] == _MAX_FRAME_SIZE
    assert kwargs["max_size"] < 1_000_000_000


# --- insecure ws:// URL triggers a cleartext-token warning ---


def test_insecure_url_warns(caplog: pytest.LogCaptureFixture) -> None:
    api = make_api("ws://localhost:8123")
    with patch("domovoy.plugins.hass.api.connect"), patch(
        "domovoy.plugins.hass.api._logcore.warning",
    ) as warn:
        api._HassWebsocketApi__connect_to_ha()  # type: ignore[attr-defined]
    assert warn.called
    assert "insecure" in warn.call_args.args[0].lower()


def test_secure_url_does_not_warn() -> None:
    api = make_api("wss://localhost:8123")
    with patch("domovoy.plugins.hass.api.connect"), patch(
        "domovoy.plugins.hass.api._logcore.warning",
    ) as warn:
        api._HassWebsocketApi__connect_to_ha()  # type: ignore[attr-defined]
    assert not warn.called


# --- commands fail fast (not hang) when not connected ---


async def test_send_command_fails_fast_when_not_connected() -> None:
    api = make_api()
    # __is_connected defaults to False
    with pytest.raises(HassApiConnectionError):
        await api.ping()


# --- an in-flight command is failed (not orphaned) on teardown ---


async def test_pending_commands_failed_on_teardown() -> None:
    api = make_api()
    api._HassWebsocketApi__is_connected = True  # type: ignore[attr-defined]

    # Register a fake in-flight op whose future nobody will ever resolve.
    fut: asyncio.Future[Any] = asyncio.get_event_loop().create_future()
    api._HassWebsocketApi__in_flight_ops[5] = ({"id": 5}, fut)  # type: ignore[attr-defined]

    api._HassWebsocketApi__fail_pending_commands(HassApiConnectionError())  # type: ignore[attr-defined]

    assert fut.done()
    with pytest.raises(HassApiConnectionError):
        fut.result()
    assert api._HassWebsocketApi__in_flight_ops == {}  # type: ignore[attr-defined]


# --- stop() interrupts the retry loop even if never connected ---


async def test_stop_interrupts_retry_loop() -> None:
    api = make_api()

    async def always_fail(*_args: object, **_kwargs: object) -> None:
        raise ConnectionError("down")

    slept = asyncio.Event()

    async def sleep_then_wait(_delay: float) -> None:
        # Signal that we entered the backoff, then stop the api mid-wait.
        slept.set()
        # Emulate the real __sleep_or_stop returning early on stop.
        await api._HassWebsocketApi__stop_event.wait()  # type: ignore[attr-defined]

    with (
        patch.object(api, "_HassWebsocketApi__connect_to_ha", side_effect=always_fail),
        patch.object(api, "_HassWebsocketApi__sleep_or_stop", side_effect=sleep_then_wait),
        patch.object(api, "_HassWebsocketApi__notify_connection_state_update"),
    ):
        future: asyncio.Future[None] = asyncio.get_event_loop().create_future()
        task = asyncio.create_task(api._connect_and_listen(future))

        await asyncio.wait_for(slept.wait(), timeout=1)
        api.stop()

        await asyncio.wait_for(task, timeout=1)

    # The loop exited, the start future resolved (no infinite hang), and
    # the running flag was cleared.
    assert future.done()
    assert future.result() is None
    assert api._HassWebsocketApi__is_running is False  # type: ignore[attr-defined]


# --- a failed auth closes the websocket (no leaked connections) ---


async def test_failed_connection_closes_websocket() -> None:
    api = make_api()
    ws = AsyncMock()
    call_count = 0

    async def connect_then_succeed(*_args: object, **_kwargs: object) -> AsyncMock:
        return ws

    async def fail_auth_once(*_args: object, **_kwargs: object) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise ConnectionError("boom")

    with (
        patch.object(api, "_HassWebsocketApi__connect_to_ha", side_effect=connect_then_succeed),
        patch.object(api, "_HassWebsocketApi__sleep_or_stop", new_callable=AsyncMock),
        patch.object(api, "_HassWebsocketApi__authenticate", side_effect=fail_auth_once),
        patch.object(api, "_HassWebsocketApi__notify_connection_state_update"),
        patch.object(api, "_HassWebsocketApi__prep_for_connection"),
        patch.object(api, "hass_message_receiver", new_callable=AsyncMock),
        patch.object(api, "producer_handler", new_callable=AsyncMock),
    ):
        future: asyncio.Future[None] = asyncio.get_event_loop().create_future()
        await api._connect_and_listen(future)

    # The websocket from the first (failed) attempt must have been closed.
    ws.close.assert_awaited()


# --- success:false with no error does not raise InvalidStateError ---


async def test_success_false_does_not_crash_receiver() -> None:
    api = make_api()
    api._HassWebsocketApi__is_connected = True  # type: ignore[attr-defined]

    fut: asyncio.Future[Any] = asyncio.get_event_loop().create_future()
    api._HassWebsocketApi__in_flight_ops[7] = ({"id": 7}, fut)  # type: ignore[attr-defined]

    ws = _FakeWebsocket(
        [
            {"id": 7, "type": "result", "success": False},
        ],
    )

    # If this fix regressed, the receiver would raise InvalidStateError and return
    # after tearing down. We assert it completes cleanly and the future carries
    # the command error exception (not a set_result-after-set_exception crash).
    await api.hass_message_receiver(ws)  # type: ignore[arg-type]

    assert fut.done()
    with pytest.raises(Exception):  # HassApiCommandError  # noqa: B017, PT011
        fut.result()


# --- malformed messages (missing id/type) don't tear down receiver ---


async def test_missing_id_message_does_not_kill_receiver() -> None:
    api = make_api()
    api._HassWebsocketApi__is_connected = True  # type: ignore[attr-defined]

    fut: asyncio.Future[Any] = asyncio.get_event_loop().create_future()
    api._HassWebsocketApi__in_flight_ops[9] = ({"id": 9}, fut)  # type: ignore[attr-defined]

    ws = _FakeWebsocket(
        [
            {"type": "result", "success": True},  # missing id
            {"id": 9, "type": "result", "success": True, "result": "ok"},  # valid, after
        ],
    )

    await api.hass_message_receiver(ws)  # type: ignore[arg-type]

    # The valid message after the malformed one was still processed.
    assert fut.done()
    assert fut.result()["result"] == "ok"


# --- event without event_type/variables is skipped, not misrouted ---


async def test_event_without_type_or_variables_skipped() -> None:
    api = make_api()
    api._HassWebsocketApi__is_connected = True  # type: ignore[attr-defined]

    received: list[tuple[Any, Any]] = []

    async def callback(event_id: Any, data: Any) -> None:
        received.append((event_id, data))

    api._HassWebsocketApi__event_callbacks[3] = callback  # type: ignore[attr-defined]

    ws = _FakeWebsocket(
        [
            # An event frame with neither event_type nor variables.
            {"id": 3, "type": "event", "event": {"something": "else"}},
        ],
    )

    await api.hass_message_receiver(ws)  # type: ignore[arg-type]

    # The callback was never invoked with stale/garbage data.
    assert received == []


# --- producer survives a stale in-flight id on parse error ---


async def test_producer_survives_missing_in_flight_op() -> None:
    api = make_api()

    # Queue a message whose in-flight op was already cleaned up.
    api._HassWebsocketApi__cmd_queue.put_nowait({"id": 42, "type": "ping"})  # type: ignore[attr-defined]

    ws = AsyncMock()

    with patch(
        "domovoy.plugins.hass.api.encode_message",
        side_effect=__import__(
            "domovoy.plugins.hass.exceptions",
            fromlist=["HassApiParseError"],
        ).HassApiParseError,
    ):
        task = asyncio.create_task(api.producer_handler(ws))
        # Give the producer a moment to process the message and (not) crash.
        await asyncio.sleep(0.05)
        assert not task.done(), "producer should not have crashed on missing in-flight op"
        task.cancel()
        # producer_handler swallows CancelledError and returns cleanly.
        await asyncio.gather(task, return_exceptions=True)


# --- producer is event-driven (no busy-poll) ---


async def test_producer_delivers_immediately() -> None:
    api = make_api()
    ws = AsyncMock()

    task = asyncio.create_task(api.producer_handler(ws))
    # Enqueue after the producer has started blocking on get().
    await asyncio.sleep(0)
    api._HassWebsocketApi__cmd_queue.put_nowait({"id": 1, "type": "ping"})  # type: ignore[attr-defined]

    # A busy-poll implementation would take ~0.25s; event-driven delivers well
    # under that.
    for _ in range(20):
        await asyncio.sleep(0.005)
        if ws.send.await_count >= 1:
            break

    assert ws.send.await_count >= 1
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# --- subscribe registers callback before the response resolves ---


async def test_subscribe_registers_callback_before_response() -> None:
    api = make_api()
    api._HassWebsocketApi__is_connected = True  # type: ignore[attr-defined]

    async def callback(_event_type: str, _data: dict[str, Any]) -> None: ...

    registered_at_send: dict[str, bool] = {}

    original_put = api._HassWebsocketApi__cmd_queue.put_nowait  # type: ignore[attr-defined]

    def spy_put(item: Any) -> None:
        # At the moment the command is queued, the callback must already be
        # registered under its id.
        cid = item["id"]
        registered_at_send["registered"] = cid in api._HassWebsocketApi__event_callbacks  # type: ignore[attr-defined]
        # Resolve the future immediately so subscribe_events returns.
        _cmd, fut = api._HassWebsocketApi__in_flight_ops[cid]  # type: ignore[attr-defined]
        fut.set_result({"id": cid, "type": "result", "success": True})
        original_put(item)

    with patch.object(api._HassWebsocketApi__cmd_queue, "put_nowait", side_effect=spy_put):  # type: ignore[attr-defined]
        sub_id = await api.subscribe_events(callback)

    assert registered_at_send.get("registered") is True
    assert api._HassWebsocketApi__event_callbacks[sub_id] is callback  # type: ignore[attr-defined]


class _FakeWebsocket:
    """Minimal async-iterable websocket stand-in yielding pre-parsed messages.

    hass_message_receiver iterates raw frames and calls parse_message on each,
    so we bypass parsing by patching it to return the dict directly.
    """

    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self._messages = messages

    def __aiter__(self) -> _FakeWebsocket:
        self._iter = iter(self._messages)
        return self

    async def __anext__(self) -> dict[str, Any]:
        try:
            return next(self._iter)
        except StopIteration as e:
            raise StopAsyncIteration from e


@pytest.fixture(autouse=True)
def _passthrough_parse() -> Any:
    """Make parse_message return its input unchanged for the fake websocket."""
    with patch("domovoy.plugins.hass.api.parse_message", side_effect=lambda m, **_k: m):
        yield
