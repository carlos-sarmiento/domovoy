"""MQTT plugin (``self.mqtt``) tests.

No live broker is required: an in-memory broker double (``FakeBroker`` /
``FakeClient``) stands in for ``aiomqtt.Client`` through the ``MqttCore``
client-factory seam. Covers:

- wildcard topic matching table tests (``+`` / ``#`` edge cases, ``$`` topics)
- topic filter/name validation
- publish (payload encoding: str/bytes/dict/dataclass; invalid types raise)
- publish-while-down raises ``DomovoyMqttNotConnectedError`` (documented policy)
- ``wait_for_connection`` helper
- reconnect simulation proving subscription replay (exactly once per reconnect)
- raw ``listen()`` delivering actual topic + str payload (flexible signatures)
- typed ``listen(into=...)`` pyserde parse + log-and-drop on malformed payload
- unsubscribe via ``cancel_callback`` and cleanup on app termination
- ``DomovoyMqttNotEnabledError`` when no ``mqtt:`` block is configured
- ``MqttConfig`` validation
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Self
from unittest.mock import AsyncMock, patch

import aiomqtt
import pytest
from serde import deserialize

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.configuration import MqttConfig
from domovoy.core.errors import DomovoyMqttNotEnabledError
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.mqtt import (
    DomovoyMqttError,
    DomovoyMqttNotConnectedError,
    MqttCore,
    topic_matches_filter,
    validate_topic_filter,
    validate_topic_name,
)
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.plugins.mqtt import MqttPlugin

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


# ---------------------------------------------------------------------------
# Shared test infrastructure
# ---------------------------------------------------------------------------


class _FakeConfig:
    timezone = "UTC"
    dry_run = False

    def get_timezone(self):  # noqa: ANN202
        import pytz  # noqa: PLC0415

        return pytz.timezone(self.timezone)


def _patch_config():  # noqa: ANN202
    cfg = _FakeConfig()
    return [
        patch("domovoy.core.utils.get_main_config", return_value=cfg),
        patch("domovoy.core.services.callback_register.get_main_config", return_value=cfg),
        patch("domovoy.core.app_infra.get_main_config", return_value=cfg),
        patch("domovoy.core.services.mqtt.core.get_main_config", return_value=cfg),
    ]


class _FakeMessage:
    def __init__(self, topic: str, payload: bytes) -> None:
        self.topic = topic
        self.payload = payload


class FakeClient:
    """In-memory stand-in for ``aiomqtt.Client`` driving the MqttCore seam."""

    def __init__(self, broker: FakeBroker) -> None:
        self._broker = broker
        self.subscribe_calls: list[tuple[str, int]] = []
        self.unsubscribe_calls: list[str] = []
        self.published: list[tuple[str, Any, int, bool]] = []
        self._queue: asyncio.Queue[_FakeMessage | Exception] = asyncio.Queue()
        self.entered = False

    # -- async context manager (connection lifecycle) --

    async def __aenter__(self) -> Self:
        if self._broker.connect_failures > 0:
            self._broker.connect_failures -= 1
            msg = "simulated connect failure"
            raise aiomqtt.MqttError(msg)
        self.entered = True
        self._broker.active_client = self
        self._broker.connect_count += 1
        self._broker.connected_event.set()
        return self

    async def __aexit__(self, *exc: object) -> bool:
        self._broker.active_client = None
        self._broker.connected_event.clear()
        return False

    # -- MqttClientLike surface --

    @property
    def messages(self) -> AsyncIterator[_FakeMessage]:
        return self._message_iterator()

    async def _message_iterator(self) -> AsyncIterator[_FakeMessage]:
        while True:
            item = await self._queue.get()
            if isinstance(item, Exception):
                raise item
            yield item

    async def subscribe(self, topic: str, qos: int = 0) -> None:
        self.subscribe_calls.append((topic, qos))

    async def unsubscribe(self, topic: str) -> None:
        self.unsubscribe_calls.append(topic)

    async def publish(
        self,
        topic: str,
        payload: Any = None,  # noqa: ANN401
        qos: int = 0,
        retain: bool = False,  # noqa: FBT001, FBT002
    ) -> None:
        if self._broker.publish_error is not None:
            raise self._broker.publish_error
        self.published.append((topic, payload, qos, retain))

    # -- broker-side controls --

    def deliver(self, topic: str, payload: bytes | str) -> None:
        payload_bytes = payload.encode("utf-8") if isinstance(payload, str) else payload
        self._queue.put_nowait(_FakeMessage(topic, payload_bytes))

    def drop_connection(self) -> None:
        self._queue.put_nowait(aiomqtt.MqttError("simulated connection drop"))


class FakeBroker:
    """Factory + shared state for FakeClients across (re)connect cycles."""

    def __init__(self) -> None:
        self.clients: list[FakeClient] = []
        self.active_client: FakeClient | None = None
        self.connect_count = 0
        self.connect_failures = 0
        self.publish_error: Exception | None = None
        self.connected_event = asyncio.Event()

    def factory(self) -> FakeClient:
        client = FakeClient(self)
        self.clients.append(client)
        return client


def _make_config(**overrides: Any) -> MqttConfig:
    values: dict[str, Any] = {
        "host": "broker.test",
        "reconnect_min_seconds": 0.01,
        "reconnect_max_seconds": 0.05,
    }
    values.update(overrides)
    return MqttConfig(**values)


async def _start_core(broker: FakeBroker, **config_overrides: Any) -> MqttCore:
    core = MqttCore(_make_config(**config_overrides), client_factory=broker.factory)
    core.start()
    assert await core.wait_for_connection(timeout=2.0)
    return core


async def _wait_until(predicate, timeout: float = 2.0) -> None:  # noqa: ANN001, ASYNC109
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


def _build_wrapper(*, status: AppStatus = AppStatus.RUNNING) -> AppWrapper:
    from unittest.mock import MagicMock  # noqa: PLC0415

    return AppWrapper(
        config=MagicMock(),
        app_name="mqtt_test_app",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="MqttTestApp",
        status=status,
        logging_config_name="test",
        app_name_for_logs="MqttTestApp.mqtt_test_app",
    )


def _make_register(mqtt_core: MqttCore | None) -> CallbackRegister:
    resources = DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
    )
    with patch("domovoy.core.services.callback_register.get_main_config", return_value=_FakeConfig()):
        return CallbackRegister(resources, AsyncMock(), mqtt_core)


# ---------------------------------------------------------------------------
# Wildcard matching — table tests (MQTT spec 4.7)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("topic_filter", "topic", "expected"),
    [
        # exact matches
        ("a/b/c", "a/b/c", True),
        ("a/b/c", "a/b", False),
        ("a/b/c", "a/b/c/d", False),
        ("a/b/c", "a/b/x", False),
        # case sensitivity
        ("Sport", "sport", False),
        # '+' single-level wildcard
        ("a/+/c", "a/b/c", True),
        ("a/+/c", "a/x/c", True),
        ("a/+/c", "a/b/x", False),
        ("a/+/c", "a/c", False),
        ("a/+/c", "a/b/b/c", False),
        ("+", "a", True),
        ("+", "a/b", False),
        ("+/+", "a/b", True),
        # '+' matches an empty level
        ("a/+/c", "a//c", True),
        ("+/b", "/b", True),
        # '#' multi-level wildcard
        ("#", "a", True),
        ("#", "a/b/c", True),
        ("a/#", "a/b", True),
        ("a/#", "a/b/c/d", True),
        # '#' matches the parent level itself (spec: 'sport/#' matches 'sport')
        ("sport/#", "sport", True),
        ("a/#", "b/c", False),
        # combined
        ("a/+/#", "a/b", True),
        ("a/+/#", "a/b/c/d", True),
        ("a/+/#", "a", False),
        # '$' topics must not match filters starting with a wildcard (spec 4.7.2)
        ("#", "$SYS/broker/load", False),
        ("+/broker/load", "$SYS/broker/load", False),
        ("$SYS/#", "$SYS/broker/load", True),
        ("$SYS/broker/+", "$SYS/broker/load", True),
        # empty-ish edge cases
        ("a/b", "", False),
        ("/", "/", True),
        ("+/+", "/", True),
    ],
)
def test_topic_matching_table(topic_filter: str, topic: str, *, expected: bool) -> None:
    assert topic_matches_filter(topic_filter, topic) is expected


@pytest.mark.parametrize(
    "bad_filter",
    ["", "a/#/b", "a/b#", "#/", "a/b+", "a/+b/c", "a\x00b"],
)
def test_invalid_topic_filters_raise(bad_filter: str) -> None:
    with pytest.raises(DomovoyMqttError):
        validate_topic_filter(bad_filter)


@pytest.mark.parametrize("good_filter", ["a", "a/b/c", "+", "#", "a/+/c", "a/#", "$SYS/#", "/", "a//b"])
def test_valid_topic_filters_pass(good_filter: str) -> None:
    validate_topic_filter(good_filter)


@pytest.mark.parametrize("bad_topic", ["", "a/#", "a/+/b", "#", "+", "a\x00b"])
def test_invalid_publish_topics_raise(bad_topic: str) -> None:
    with pytest.raises(DomovoyMqttError):
        validate_topic_name(bad_topic)


# ---------------------------------------------------------------------------
# MqttConfig validation
# ---------------------------------------------------------------------------


def test_config_validate_accepts_defaults() -> None:
    MqttConfig(host="broker.local").validate()


@pytest.mark.parametrize(
    "overrides",
    [
        {"host": ""},
        {"port": 0},
        {"port": 70000},
        {"keepalive": 0},
        {"reconnect_min_seconds": 0.0},
        {"reconnect_min_seconds": 10.0, "reconnect_max_seconds": 1.0},
        {"client_id": ""},
    ],
)
def test_config_validate_rejects_bad_values(overrides: dict[str, Any]) -> None:
    values: dict[str, Any] = {"host": "broker.local"}
    values.update(overrides)
    with pytest.raises(ValueError, match="mqtt\\."):
        MqttConfig(**values).validate()


# ---------------------------------------------------------------------------
# MqttCore: connection, publish, reconnect, replay
# ---------------------------------------------------------------------------


async def test_core_connects_and_publishes() -> None:
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        await core.publish("cmnd/heater/POWER", "ON", qos=1, retain=True)
        assert broker.active_client is not None
        assert broker.active_client.published == [("cmnd/heater/POWER", "ON", 1, True)]
    finally:
        await core.stop()


async def test_publish_while_disconnected_raises() -> None:
    broker = FakeBroker()
    core = MqttCore(_make_config(), client_factory=broker.factory)
    # Not started: definitely disconnected.
    with pytest.raises(DomovoyMqttNotConnectedError, match="not connected"):
        await core.publish("some/topic", "payload")


async def test_publish_during_outage_raises_then_recovers() -> None:
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        client = broker.active_client
        assert client is not None
        client.drop_connection()
        await _wait_until(lambda: not core.is_connected())

        with pytest.raises(DomovoyMqttNotConnectedError):
            await core.publish("some/topic", "payload")

        # wait_for_connection resolves once the loop reconnects.
        assert await core.wait_for_connection(timeout=2.0)
        await core.publish("some/topic", "payload")
        assert broker.active_client is not None
        assert broker.active_client.published == [("some/topic", "payload", 0, False)]
    finally:
        await core.stop()


async def test_wait_for_connection_times_out_when_down() -> None:
    broker = FakeBroker()
    core = MqttCore(_make_config(), client_factory=broker.factory)
    assert await core.wait_for_connection(timeout=0.05) is False


async def test_publish_wraps_broker_errors() -> None:
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        broker.publish_error = aiomqtt.MqttError("boom")
        with pytest.raises(DomovoyMqttError, match="publish"):
            await core.publish("a/b", "x")
    finally:
        await core.stop()


async def test_subscriptions_replay_on_reconnect_exactly_once() -> None:
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        handler = AsyncMock()
        core.add_subscription("mqtt-1", "tele/+/SENSOR", 1, handler)
        core.add_subscription("mqtt-2", "zigbee2mqtt/#", 0, handler)

        first_client = broker.active_client
        assert first_client is not None
        await _wait_until(lambda: len(first_client.subscribe_calls) == 2)

        # Drop the connection; a NEW client must re-subscribe both filters
        # exactly once each (replay from the registry, not from the client).
        first_client.drop_connection()
        await _wait_until(lambda: broker.connect_count == 2)
        assert await core.wait_for_connection(timeout=2.0)

        second_client = broker.active_client
        assert second_client is not None
        assert second_client is not first_client
        assert sorted(second_client.subscribe_calls) == [("tele/+/SENSOR", 1), ("zigbee2mqtt/#", 0)]
        # No duplicates: each filter exactly once on the new session.
        assert len(second_client.subscribe_calls) == 2
    finally:
        await core.stop()


async def test_subscription_added_during_outage_becomes_live_on_reconnect() -> None:
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        client = broker.active_client
        assert client is not None
        client.drop_connection()
        await _wait_until(lambda: not core.is_connected())

        handler = AsyncMock()
        core.add_subscription("mqtt-late", "late/topic", 0, handler)

        assert await core.wait_for_connection(timeout=2.0)
        new_client = broker.active_client
        assert new_client is not None
        assert ("late/topic", 0) in new_client.subscribe_calls
    finally:
        await core.stop()


async def test_reconnect_after_connect_failures() -> None:
    broker = FakeBroker()
    broker.connect_failures = 2  # first two attempts fail, third succeeds
    core = MqttCore(_make_config(), client_factory=broker.factory)
    core.start()
    try:
        assert await core.wait_for_connection(timeout=2.0)
        assert broker.connect_count == 1
        assert len(broker.clients) == 3
    finally:
        await core.stop()


async def test_dispatch_routes_by_wildcard_and_passes_actual_topic() -> None:
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        received: list[tuple[str, str, bytes]] = []

        async def handler(sub_id: str, topic: str, payload: bytes) -> None:
            received.append((sub_id, topic, payload))

        core.add_subscription("mqtt-a", "tele/+/SENSOR", 0, handler)
        core.add_subscription("mqtt-b", "tele/office/#", 0, handler)
        core.add_subscription("mqtt-c", "other/topic", 0, handler)

        client = broker.active_client
        assert client is not None
        client.deliver("tele/office/SENSOR", b'{"temp": 21}')

        await _wait_until(lambda: len(received) == 2)
        assert sorted(r[0] for r in received) == ["mqtt-a", "mqtt-b"]
        assert all(r[1] == "tele/office/SENSOR" for r in received)
        assert all(r[2] == b'{"temp": 21}' for r in received)
    finally:
        await core.stop()


async def test_handler_exception_does_not_kill_dispatch() -> None:
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        received: list[str] = []

        async def bad_handler(sub_id: str, topic: str, payload: bytes) -> None:
            msg = "handler exploded"
            raise RuntimeError(msg)

        async def good_handler(sub_id: str, topic: str, payload: bytes) -> None:
            received.append(topic)

        core.add_subscription("mqtt-bad", "t/#", 0, bad_handler)
        core.add_subscription("mqtt-good", "t/#", 0, good_handler)

        client = broker.active_client
        assert client is not None
        client.deliver("t/1", b"x")
        await _wait_until(lambda: len(received) == 1)

        client.deliver("t/2", b"y")
        await _wait_until(lambda: len(received) == 2)
        assert core.is_connected()
    finally:
        await core.stop()


async def test_remove_subscription_unsubscribes_only_last_user() -> None:
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        handler = AsyncMock()
        core.add_subscription("mqtt-1", "shared/topic", 0, handler)
        core.add_subscription("mqtt-2", "shared/topic", 0, handler)
        client = broker.active_client
        assert client is not None

        core.remove_subscription("mqtt-1")
        await asyncio.sleep(0.02)
        assert client.unsubscribe_calls == []  # still one user left

        core.remove_subscription("mqtt-2")
        await _wait_until(lambda: client.unsubscribe_calls == ["shared/topic"])
    finally:
        await core.stop()


async def test_stop_is_idempotent_and_clears_connection() -> None:
    broker = FakeBroker()
    core = await _start_core(broker)
    await core.stop()
    await core.stop()
    assert not core.is_connected()
    with pytest.raises(DomovoyMqttNotConnectedError):
        await core.publish("a/b", "x")


async def test_add_subscription_validates_filter() -> None:
    broker = FakeBroker()
    core = MqttCore(_make_config(), client_factory=broker.factory)
    with pytest.raises(DomovoyMqttError):
        core.add_subscription("mqtt-x", "bad/#/filter", 0, AsyncMock())


async def test_dry_run_skips_publish() -> None:
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        cfg = _FakeConfig()
        cfg.dry_run = True
        with patch("domovoy.core.services.mqtt.core.get_main_config", return_value=cfg):
            await core.publish("a/b", "x")
        assert broker.active_client is not None
        assert broker.active_client.published == []
    finally:
        await core.stop()


# ---------------------------------------------------------------------------
# Secret coercion
# ---------------------------------------------------------------------------


def test_core_coerces_secret_mapping_to_secret_ref() -> None:
    from domovoy.core.services.secrets.secret_ref import SecretRef

    core = MqttCore(_make_config(username="plain", password={"secret": "mqtt_pw"}))
    assert core._username == "plain"  # noqa: SLF001
    assert isinstance(core._password, SecretRef)  # noqa: SLF001
    assert core._password.key == "mqtt_pw"  # noqa: SLF001


def test_core_rejects_bad_credential_shape() -> None:
    with pytest.raises(DomovoyMqttError, match="credential"):
        MqttCore(_make_config(password=12345))


# ---------------------------------------------------------------------------
# CallbackRegister integration + MqttPlugin
# ---------------------------------------------------------------------------


@deserialize
@dataclass
class _ButtonPayload:
    action: str
    battery: int = 100


async def test_plugin_raises_when_mqtt_not_configured() -> None:
    wrapper = _build_wrapper()
    register = _make_register(None)
    plugin = MqttPlugin("mqtt", wrapper, None, register)

    assert plugin.is_enabled() is False
    with pytest.raises(DomovoyMqttNotEnabledError):
        plugin.listen("some/topic", AsyncMock())
    with pytest.raises(DomovoyMqttNotEnabledError):
        await plugin.publish("some/topic", "x")
    with pytest.raises(DomovoyMqttNotEnabledError):
        await plugin.wait_for_connection(timeout=0.01)
    with pytest.raises(DomovoyMqttNotEnabledError):
        plugin.is_connected()


async def test_plugin_listen_delivers_topic_and_str_payload() -> None:
    patchers = _patch_config()
    for p in patchers:
        p.start()
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        wrapper = _build_wrapper()
        register = _make_register(core)
        plugin = MqttPlugin("mqtt", wrapper, core, register)

        received: list[tuple[str, str]] = []

        async def on_message(topic: str, payload: str) -> None:
            received.append((topic, payload))

        callback_id = plugin.listen("zigbee2mqtt/+/action", on_message)
        assert callback_id.startswith("mqtt-")
        assert callback_id in wrapper.mqtt_callbacks

        client = broker.active_client
        assert client is not None
        await _wait_until(lambda: ("zigbee2mqtt/+/action", 0) in client.subscribe_calls)

        client.deliver("zigbee2mqtt/button_kitchen/action", "single")
        await _wait_until(lambda: len(received) == 1)
        assert received == [("zigbee2mqtt/button_kitchen/action", "single")]

        # Stats: times_called incremented on the registration.
        assert wrapper.mqtt_callbacks[callback_id].times_called == 1
    finally:
        await core.stop()
        for p in patchers:
            p.stop()


async def test_plugin_listen_flexible_signature_subsets() -> None:
    patchers = _patch_config()
    for p in patchers:
        p.start()
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        wrapper = _build_wrapper()
        register = _make_register(core)
        plugin = MqttPlugin("mqtt", wrapper, core, register)

        seen: dict[str, Any] = {}

        async def payload_only(payload: str) -> None:
            seen["payload_only"] = payload

        def sync_bytes_only(payload_bytes: bytes) -> None:
            seen["bytes_only"] = payload_bytes

        async def no_args() -> None:
            seen["no_args"] = True

        async def kwargs_style(**kwargs: Any) -> None:
            seen["kwargs"] = kwargs

        plugin.listen("t/a", payload_only)
        plugin.listen("t/a", sync_bytes_only)
        plugin.listen("t/a", no_args)
        plugin.listen("t/a", kwargs_style)

        client = broker.active_client
        assert client is not None
        client.deliver("t/a", b"hello")
        await _wait_until(lambda: len(seen) == 4)

        assert seen["payload_only"] == "hello"
        assert seen["bytes_only"] == b"hello"
        assert seen["no_args"] is True
        assert seen["kwargs"] == {"topic": "t/a", "payload": "hello", "payload_bytes": b"hello"}
    finally:
        await core.stop()
        for p in patchers:
            p.stop()


async def test_plugin_typed_listen_parses_into_dataclass() -> None:
    patchers = _patch_config()
    for p in patchers:
        p.start()
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        wrapper = _build_wrapper()
        register = _make_register(core)
        plugin = MqttPlugin("mqtt", wrapper, core, register)

        received: list[tuple[str, _ButtonPayload]] = []

        async def on_button(topic: str, payload: _ButtonPayload) -> None:
            received.append((topic, payload))

        plugin.listen("zigbee2mqtt/button_kitchen", on_button, into=_ButtonPayload)

        client = broker.active_client
        assert client is not None
        client.deliver("zigbee2mqtt/button_kitchen", json.dumps({"action": "single", "battery": 87}))
        await _wait_until(lambda: len(received) == 1)

        topic, payload = received[0]
        assert topic == "zigbee2mqtt/button_kitchen"
        assert isinstance(payload, _ButtonPayload)
        assert payload.action == "single"
        assert payload.battery == 87
    finally:
        await core.stop()
        for p in patchers:
            p.stop()


async def test_plugin_typed_listen_drops_malformed_payload_and_logs() -> None:
    """Design constraint: typed parse failures are logged + dropped, never crash the app."""
    patchers = _patch_config()
    for p in patchers:
        p.start()
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        wrapper = _build_wrapper()
        register = _make_register(core)
        plugin = MqttPlugin("mqtt", wrapper, core, register)

        received: list[_ButtonPayload] = []

        async def on_button(payload: _ButtonPayload) -> None:
            received.append(payload)

        callback_id = plugin.listen("z/button", on_button, into=_ButtonPayload)

        client = broker.active_client
        assert client is not None

        with patch.object(wrapper.logger, "warning") as mock_warning:
            client.deliver("z/button", b"this is not json")
            # A subsequent GOOD message must still be delivered (drop is isolated).
            client.deliver("z/button", json.dumps({"action": "double"}))
            await _wait_until(lambda: len(received) == 1)

        assert received[0].action == "double"
        assert mock_warning.called
        # The warning must carry the topic for context.
        warning_kwargs = mock_warning.call_args
        assert warning_kwargs.kwargs.get("topic") == "z/button"

        registration = wrapper.mqtt_callbacks[callback_id]
        # The dropped message did not count as a call...
        assert registration.times_called == 1
        # ...but was recorded as a skipped_filtered history entry.
        assert registration.history is not None
        outcomes = [r.outcome for r in registration.history.recent(None)]
        assert "skipped_filtered" in [str(o) for o in outcomes]
    finally:
        await core.stop()
        for p in patchers:
            p.stop()


async def test_plugin_callback_exception_is_isolated() -> None:
    patchers = _patch_config()
    for p in patchers:
        p.start()
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        wrapper = _build_wrapper()
        register = _make_register(core)
        plugin = MqttPlugin("mqtt", wrapper, core, register)

        calls: list[str] = []

        async def explosive(topic: str) -> None:
            calls.append(topic)
            msg = "app callback exploded"
            raise RuntimeError(msg)

        callback_id = plugin.listen("t/x", explosive)
        client = broker.active_client
        assert client is not None

        client.deliver("t/x", b"1")
        await _wait_until(lambda: len(calls) == 1)
        # Second message still delivered; the app is not crashed or unsubscribed.
        client.deliver("t/x", b"2")
        await _wait_until(lambda: len(calls) == 2)

        registration = wrapper.mqtt_callbacks[callback_id]
        assert registration.last_error_datetime is not None
    finally:
        await core.stop()
        for p in patchers:
            p.stop()


async def test_cancel_callback_unsubscribes() -> None:
    patchers = _patch_config()
    for p in patchers:
        p.start()
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        wrapper = _build_wrapper()
        register = _make_register(core)
        plugin = MqttPlugin("mqtt", wrapper, core, register)

        received: list[str] = []

        async def on_message(payload: str) -> None:
            received.append(payload)

        callback_id = plugin.listen("t/cancel", on_message)
        client = broker.active_client
        assert client is not None
        await _wait_until(lambda: ("t/cancel", 0) in client.subscribe_calls)

        register.cancel_callback(wrapper, callback_id)
        assert callback_id not in wrapper.mqtt_callbacks
        await _wait_until(lambda: client.unsubscribe_calls == ["t/cancel"])

        # A message delivered after cancellation is not dispatched.
        client.deliver("t/cancel", "late")
        await asyncio.sleep(0.05)
        assert received == []
    finally:
        await core.stop()
        for p in patchers:
            p.stop()


async def test_cancel_all_callbacks_on_termination_cleans_up() -> None:
    """Hot reload / termination path: cancel_all_callbacks removes MQTT subscriptions."""
    patchers = _patch_config()
    for p in patchers:
        p.start()
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        wrapper = _build_wrapper()
        register = _make_register(core)
        plugin = MqttPlugin("mqtt", wrapper, core, register)

        plugin.listen("t/one", AsyncMock())
        plugin.listen("t/two", AsyncMock())
        assert len(wrapper.mqtt_callbacks) == 2

        # MQTT ids must NOT accumulate in the engine-level
        # __callback_to_wrapper_mappings (that map is only for apscheduler ids);
        # leaving them there pins terminated wrappers across reloads.
        engine_map = register._CallbackRegister__callback_to_wrapper_mappings  # type: ignore[attr-defined]
        assert engine_map == {}

        register.cancel_all_callbacks(wrapper)
        assert wrapper.mqtt_callbacks == {}
        assert engine_map == {}

        client = broker.active_client
        assert client is not None
        await _wait_until(lambda: sorted(client.unsubscribe_calls) == ["t/one", "t/two"])

        # A fresh wrapper (reload) re-registers without duplicate invocation.
        wrapper2 = _build_wrapper()
        plugin2 = MqttPlugin("mqtt", wrapper2, core, register)
        received: list[str] = []

        async def on_message(payload: str) -> None:
            received.append(payload)

        plugin2.listen("t/one", on_message)
        await _wait_until(lambda: client.subscribe_calls.count(("t/one", 0)) == 2)
        client.deliver("t/one", "after-reload")
        await _wait_until(lambda: len(received) == 1)
        assert received == ["after-reload"]
    finally:
        await core.stop()
        for p in patchers:
            p.stop()


async def test_listener_deferred_until_app_running() -> None:
    """Subscriptions registered before RUNNING are activated by register_all_callbacks."""
    patchers = _patch_config()
    for p in patchers:
        p.start()
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        wrapper = _build_wrapper(status=AppStatus.INITIALIZING)
        register = _make_register(core)
        plugin = MqttPlugin("mqtt", wrapper, core, register)

        callback_id = plugin.listen("t/deferred", AsyncMock())
        registration = wrapper.mqtt_callbacks[callback_id]
        assert registration.is_registered is False

        client = broker.active_client
        assert client is not None
        assert ("t/deferred", 0) not in client.subscribe_calls

        wrapper.status = AppStatus.RUNNING
        register.register_all_callbacks(wrapper)
        assert registration.is_registered is True
        await _wait_until(lambda: ("t/deferred", 0) in client.subscribe_calls)
    finally:
        await core.stop()
        for p in patchers:
            p.stop()


async def test_listen_invalid_filter_raises_at_registration() -> None:
    broker = FakeBroker()
    core = MqttCore(_make_config(), client_factory=broker.factory)
    wrapper = _build_wrapper(status=AppStatus.INITIALIZING)
    register = _make_register(core)
    plugin = MqttPlugin("mqtt", wrapper, core, register)

    with pytest.raises(DomovoyMqttError, match="invalid"):
        plugin.listen("bad/#/middle", AsyncMock())
    assert wrapper.mqtt_callbacks == {}


# ---------------------------------------------------------------------------
# Publish payload encoding (plugin level)
# ---------------------------------------------------------------------------


async def test_publish_encodes_dict_and_dataclass_payloads() -> None:
    patchers = _patch_config()
    for p in patchers:
        p.start()
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        wrapper = _build_wrapper()
        register = _make_register(core)
        plugin = MqttPlugin("mqtt", wrapper, core, register)

        from serde import serialize

        @serialize
        @dataclass
        class SetState:
            state: str

        await plugin.publish("z/plug/set", {"state": "ON"})
        await plugin.publish("z/plug/set", SetState(state="OFF"))
        await plugin.publish("z/plug/set", b"raw-bytes", qos=2)
        await plugin.publish("z/plug/set", 42)
        await plugin.publish("z/plug/set", None)

        client = broker.active_client
        assert client is not None
        payloads = [p for (_, p, _, _) in client.published]
        assert json.loads(payloads[0]) == {"state": "ON"}
        assert json.loads(payloads[1]) == {"state": "OFF"}
        assert payloads[2] == b"raw-bytes"
        assert payloads[3] == 42
        assert payloads[4] is None
        assert client.published[2][2] == 2  # qos threaded through
    finally:
        await core.stop()
        for p in patchers:
            p.stop()


async def test_publish_rejects_unsupported_payload_type() -> None:
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        wrapper = _build_wrapper()
        register = _make_register(core)
        plugin = MqttPlugin("mqtt", wrapper, core, register)

        with pytest.raises(DomovoyMqttError, match="payload type"):
            await plugin.publish("a/b", object())
    finally:
        await core.stop()


async def test_publish_rejects_wildcard_topic() -> None:
    broker = FakeBroker()
    core = await _start_core(broker)
    try:
        wrapper = _build_wrapper()
        register = _make_register(core)
        plugin = MqttPlugin("mqtt", wrapper, core, register)

        with pytest.raises(DomovoyMqttError, match="wildcard"):
            await plugin.publish("a/+/b", "x")
    finally:
        await core.stop()


# ---------------------------------------------------------------------------
# add_mqtt_callback guard when MQTT is not configured (register level)
# ---------------------------------------------------------------------------


async def test_register_add_mqtt_callback_without_core_raises() -> None:
    wrapper = _build_wrapper()
    register = _make_register(None)
    with pytest.raises(DomovoyMqttNotEnabledError):
        register.add_mqtt_callback(wrapper, AsyncMock(), "a/b")


# ---------------------------------------------------------------------------
# Surfacing: GraphQL type + registration summary include MQTT callbacks
# ---------------------------------------------------------------------------


def test_registration_summary_includes_mqtt_lines() -> None:
    from domovoy.core.app_infra import MqttCallbackRegistration
    from domovoy.core.registration_summary import build_app_registration_summary

    wrapper = _build_wrapper()

    async def on_button() -> None: ...

    wrapper.mqtt_callbacks["mqtt-abc"] = MqttCallbackRegistration(
        id="mqtt-abc",
        callback=on_button,
        is_registered=True,
        topic_filter="zigbee2mqtt/+/action",
        qos=1,
        body_type=_ButtonPayload,
    )
    summary = build_app_registration_summary(wrapper)
    assert "[mqtt(zigbee2mqtt/+/action) qos=1 into=_ButtonPayload]" in summary
    assert "on_button" in summary


def test_graphql_mqtt_callback_type() -> None:
    from domovoy.core.app_infra import MqttCallbackRegistration
    from domovoy.core.services.webapi.schema import MqttCallback

    async def cb() -> None: ...

    registration = MqttCallbackRegistration(
        id="mqtt-xyz",
        callback=cb,
        is_registered=True,
        topic_filter="tele/#",
        qos=2,
    )
    gql = MqttCallback(registration)
    assert gql.callback_type == "mqtt"
    assert gql.topic_filter == "tele/#"
    assert gql.qos == 2


async def test_mcp_list_callbacks_includes_mqtt() -> None:
    from domovoy.core.app_infra import MqttCallbackRegistration
    from domovoy.core.services.webapi.mcp.tools import McpTools

    wrapper = _build_wrapper()

    async def cb() -> None: ...

    wrapper.mqtt_callbacks["mqtt-mcp"] = MqttCallbackRegistration(
        id="mqtt-mcp",
        callback=cb,
        is_registered=True,
        topic_filter="frigate/events",
        description="topic_filter='frigate/events'",
    )
    tools = McpTools(
        get_all_apps_by_name=AsyncMock(return_value={"mqtt_test_app": wrapper}),
        get_log_entries=lambda **_: [],
    )
    callbacks = await tools.list_callbacks("mqtt_test_app")
    assert callbacks is not None
    mqtt_entries = [c for c in callbacks if c["kind"] == "mqtt"]
    assert len(mqtt_entries) == 1
    assert mqtt_entries[0]["id"] == "mqtt-mcp"

    app_detail = await tools.get_app("mqtt_test_app")
    assert app_detail is not None
    assert app_detail["callback_counts"]["mqtt"] == 1


# ---------------------------------------------------------------------------
# Engine cleanup ordering guard: suppress teardown noise in core.stop()
# ---------------------------------------------------------------------------


async def test_stop_mid_message_burst_is_clean() -> None:
    broker = FakeBroker()
    core = await _start_core(broker)
    handler = AsyncMock()
    core.add_subscription("mqtt-burst", "#", 0, handler)
    client = broker.active_client
    assert client is not None
    for i in range(50):
        client.deliver(f"t/{i}", b"x")
    # Stopping mid-burst must not raise or hang.
    with contextlib.suppress(Exception):
        await asyncio.wait_for(core.stop(), timeout=2.0)
    assert not core.is_connected()
