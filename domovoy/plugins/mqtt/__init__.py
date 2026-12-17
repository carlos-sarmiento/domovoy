"""App-facing MQTT plugin — ``self.mqtt``.

Publish to and subscribe from the MQTT broker configured under the ``mqtt:``
key in ``config.yml``. The engine owns a single shared broker connection
(:class:`~domovoy.core.services.mqtt.core.MqttCore`); this plugin is the thin
per-app view over it, and every subscription is registered through the normal
callback machinery so stats, invocation history, cancellation, hot-reload
cleanup, GraphQL, and MCP ``list_callbacks`` all work unchanged.

Usage::

    # Raw subscription: payload delivered as str, actual topic included
    self.mqtt.listen("zigbee2mqtt/+/action", self.on_action)

    async def on_action(self, topic: str, payload: str) -> None:
        self.log.info("{topic} -> {payload}", topic=topic, payload=payload)

    # Typed subscription: payload parsed into a pyserde dataclass
    @deserialize
    @dataclass
    class Z2MButton:
        action: str

    self.mqtt.listen("zigbee2mqtt/button_kitchen", self.on_button, into=Z2MButton)

    async def on_button(self, payload: Z2MButton) -> None:
        ...

    # Publish (dicts / pyserde dataclasses are JSON-encoded automatically)
    await self.mqtt.publish("zigbee2mqtt/plug_office/set", {"state": "ON"})
    await self.mqtt.publish("cmnd/heater/POWER", b"ON", qos=1, retain=False)

Key behaviors:

- **Optional.** When no ``mqtt:`` block exists in ``config.yml``, every method
  raises :class:`~domovoy.core.errors.DomovoyMqttNotEnabledError` (check with
  :meth:`MqttPlugin.is_enabled`, mirroring the hass plugin).
- **Reconnect + replay.** The engine reconnects with backoff and replays all
  subscriptions on every reconnect — apps never re-subscribe manually.
- **Publish-while-down raises.** During a broker outage :meth:`publish` raises
  :class:`~domovoy.core.services.mqtt.exceptions.DomovoyMqttNotConnectedError`
  immediately (no buffering). Use :meth:`wait_for_connection` when you would
  rather wait.
- **Typed parse failures never crash the app.** A payload that cannot be
  parsed as ``into=`` is logged (with the topic) and dropped, recorded as a
  ``skipped_filtered`` history entry.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from serde.json import from_json, to_json

from domovoy.core.context import context_logger
from domovoy.core.errors import DomovoyMqttNotEnabledError
from domovoy.core.services.mqtt.exceptions import (
    DomovoyMqttError,
    DomovoyMqttNotConnectedError,
)
from domovoy.core.utils import set_callback_true_information
from domovoy.plugins.plugins import AppPlugin

if TYPE_CHECKING:
    from domovoy.core.app_infra import AppWrapper
    from domovoy.core.services.callback_register import CallbackRegister
    from domovoy.core.services.mqtt.core import MqttCore

__all__ = [
    "DomovoyMqttError",
    "DomovoyMqttNotConnectedError",
    "MqttPlugin",
]

#: Flexible-signature callback: include only the keyword parameters you need
#: from ``topic``, ``payload``, and ``payload_bytes``.
MqttListenerCallback = Callable[..., None | Awaitable[None]]

# Cap for the payload snippet included in parse-failure log lines.
_PARSE_ERROR_SNIPPET_CHARS = 256


class MqttPlugin(AppPlugin):
    """App-facing MQTT plugin (``self.mqtt``)."""

    __mqtt: MqttCore | None
    __register: CallbackRegister

    def __init__(
        self,
        name: str,
        wrapper: AppWrapper,
        mqtt_core: MqttCore | None,
        register: CallbackRegister,
    ) -> None:
        super().__init__(name, wrapper)
        self.__mqtt = mqtt_core
        self.__register = register

    # ------------------------------------------------------------------
    # Availability
    # ------------------------------------------------------------------

    def is_enabled(self) -> bool:
        """Return True when an ``mqtt:`` block is configured (mirrors ``hass.is_enabled``)."""
        return self.__mqtt is not None

    def __require_core(self) -> MqttCore:
        if self.__mqtt is None:
            raise DomovoyMqttNotEnabledError
        return self.__mqtt

    def is_connected(self) -> bool:
        """Return True when the broker connection is currently up.

        Raises :class:`DomovoyMqttNotEnabledError` when MQTT is not configured.
        """
        return self.__require_core().is_connected()

    async def wait_for_connection(self, timeout: float | None = None) -> bool:  # noqa: ASYNC109
        """Wait until the broker connection is (re-)established.

        Useful before a :meth:`publish` when the broker may be down —
        publishes are never buffered, so waiting is the app's explicit choice::

            if await self.mqtt.wait_for_connection(timeout=30):
                await self.mqtt.publish("cmnd/heater/POWER", "ON")

        Args:
            timeout: Maximum seconds to wait. ``None`` waits indefinitely.

        Returns:
            ``True`` once connected; ``False`` when the timeout elapsed first.

        Raises:
            DomovoyMqttNotEnabledError: When MQTT is not configured.

        """
        return await self.__require_core().wait_for_connection(timeout)

    # ------------------------------------------------------------------
    # Publish
    # ------------------------------------------------------------------

    async def publish(
        self,
        topic: str,
        payload: Any = None,  # noqa: ANN401
        *,
        qos: int = 0,
        retain: bool = False,
    ) -> None:
        """Publish a payload to ``topic``.

        Args:
            topic: The topic to publish to. Must not contain wildcards.
            payload: ``str``, ``bytes``, ``int``, ``float``, ``None``, a
                ``dict`` / ``list`` (JSON-encoded automatically), or a pyserde
                ``@serialize`` dataclass (serialized via ``to_json``).
            qos: MQTT Quality of Service level (0, 1, or 2).
            retain: When True, the broker retains the message for new
                subscribers.

        Raises:
            DomovoyMqttNotEnabledError: When MQTT is not configured.
            DomovoyMqttNotConnectedError: While the broker connection is down.
                Publishes are **not** buffered during an outage; use
                :meth:`wait_for_connection` to wait for reconnection first.
            DomovoyMqttError: On an invalid topic or a broker-level publish
                failure.

        """
        core = self.__require_core()
        await core.publish(topic, self.__encode_payload(payload), qos=qos, retain=retain)

    @staticmethod
    def __encode_payload(payload: Any) -> str | bytes | int | float | None:  # noqa: ANN401
        if payload is None or isinstance(payload, str | bytes | int | float):
            return payload
        if dataclasses.is_dataclass(payload) and not isinstance(payload, type):
            return to_json(payload)
        if isinstance(payload, dict | list):
            return json.dumps(payload)
        msg = (
            f"Unsupported MQTT payload type {type(payload).__name__}; use str, bytes,"
            " int, float, None, dict, list, or a pyserde dataclass"
        )
        raise DomovoyMqttError(msg)

    # ------------------------------------------------------------------
    # Subscribe
    # ------------------------------------------------------------------

    def listen(
        self,
        topic_filter: str,
        callback: MqttListenerCallback,
        *,
        into: type | None = None,
        qos: int = 0,
    ) -> str:
        """Subscribe to an MQTT topic filter (wildcards supported).

        The callback follows the flexible-signature convention — include only
        the keyword parameters you need:

        - ``topic`` (``str``): the actual topic the message arrived on (useful
          with ``+`` / ``#`` wildcard filters).
        - ``payload``: the decoded payload — a ``str`` by default, or an
          instance of ``into`` when a typed parse is requested.
        - ``payload_bytes`` (``bytes``): the raw payload bytes (for binary
          payloads).

        When ``into=`` is given, the payload is parsed from JSON into that
        pyserde ``@deserialize`` dataclass before delivery. A payload that
        fails to parse is **logged and dropped** (with the topic for context)
        — the app never crashes; the drop is recorded as a
        ``skipped_filtered`` history entry on the callback.

        Subscriptions survive broker outages: the engine replays every active
        topic filter on reconnect. Cancel early with
        ``self.callbacks.cancel_callback(callback_id)``; termination and hot
        reload clean up automatically.

        Args:
            topic_filter: An MQTT topic filter, e.g. ``"zigbee2mqtt/+/action"``
                or ``"tele/#"``. Validated per the MQTT spec at registration
                time.
            callback: Sync or async callable receiving any subset of
                ``topic``, ``payload``, ``payload_bytes`` as keyword arguments.
            into: Optional pyserde ``@deserialize`` dataclass for typed JSON
                payload parsing.
            qos: MQTT Quality of Service for the subscription (0, 1, or 2).

        Returns:
            The callback id, usable with
            :meth:`~domovoy.plugins.callbacks.CallbacksPlugin.cancel_callback`.

        Raises:
            DomovoyMqttNotEnabledError: When MQTT is not configured (the app
                enters FAILED state when raised from ``initialize()``).
            DomovoyMqttError: When the topic filter is invalid.

        """
        context_logger.set(self._wrapper.logger)

        signature = inspect.signature(callback)
        params = signature.parameters
        has_var_keyword = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        valid_params = set(params.keys())

        async def dispatch(topic: str, payload: Any, payload_bytes: bytes) -> None:  # noqa: ANN401
            if has_var_keyword:
                call_args: dict[str, Any] = {
                    "topic": topic,
                    "payload": payload,
                    "payload_bytes": payload_bytes,
                }
            else:
                call_args = {}
                if "topic" in valid_params:
                    call_args["topic"] = topic
                if "payload" in valid_params:
                    call_args["payload"] = payload
                if "payload_bytes" in valid_params:
                    call_args["payload_bytes"] = payload_bytes

            result = callback(**call_args)
            if inspect.isawaitable(result):
                await result

        set_callback_true_information(dispatch, callback)
        instrumented_callback = self._wrapper.instrument_app_callback(dispatch)

        @self._wrapper.handle_exception_and_logging(callback)
        async def mqtt_message_callback(callback_id: str, topic: str, payload_bytes: bytes) -> None:
            if into is not None:
                try:
                    payload: Any = from_json(into, payload_bytes.decode("utf-8"))
                except Exception as e:
                    # Design constraint: typed parse failures are
                    # logged with topic context and DROPPED — never crash the app.
                    snippet = payload_bytes[:_PARSE_ERROR_SNIPPET_CHARS]
                    self._wrapper.logger.warning(
                        "Dropping MQTT message on topic {topic!r}: payload could not be parsed"
                        " as {into_name}: {error}. Payload (first {cap} bytes): {snippet!r}",
                        topic=topic,
                        into_name=into.__name__,
                        error=str(e),
                        cap=_PARSE_ERROR_SNIPPET_CHARS,
                        snippet=snippet,
                    )
                    self._wrapper.record_skipped_filtered(
                        callback_id,
                        f"mqtt payload on topic {topic!r} failed to parse as {into.__name__}",
                        (topic,),
                    )
                    return
            else:
                payload = payload_bytes.decode("utf-8", errors="replace")

            await instrumented_callback(callback_id, topic, payload, payload_bytes)

        return self.__register.add_mqtt_callback(
            self._wrapper,
            mqtt_message_callback,
            topic_filter,
            qos=qos,
            body_type=into,
        )
