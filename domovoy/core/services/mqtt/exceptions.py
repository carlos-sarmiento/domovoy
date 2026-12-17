"""MQTT service exceptions.

Named ``DomovoyMqtt*`` to avoid clashing with ``aiomqtt.MqttError`` at import
sites that use both.
"""

from domovoy.core.errors import DomovoyError


class DomovoyMqttError(DomovoyError):
    """Base error for the MQTT service (invalid filter, publish failure, ...)."""


class DomovoyMqttNotConnectedError(DomovoyMqttError):
    """Raised by ``publish()`` while the broker connection is down.

    Documented policy: publishes are **not** buffered during an outage — the
    call fails fast so the app can decide what to do (retry, drop, or wait via
    ``self.mqtt.wait_for_connection()``). Subscriptions, in contrast, are
    replayed automatically on reconnect.
    """

    def __init__(self, topic: str) -> None:
        super().__init__(
            f"Cannot publish to MQTT topic {topic!r}: not connected to the broker."
            " Publishes are not buffered while disconnected; use"
            " `await self.mqtt.wait_for_connection()` to wait for the connection"
            " to be (re-)established before publishing.",
        )
