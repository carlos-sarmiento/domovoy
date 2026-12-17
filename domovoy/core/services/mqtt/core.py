"""Engine-owned MQTT broker connection (``MqttCore``).

Mirrors the engine-service / app-plugin split used by ``HttpCore`` and
``HassCore``: the engine owns exactly one broker connection shared by every
app; apps talk to it through :class:`~domovoy.plugins.mqtt.MqttPlugin`
(``self.mqtt``), and subscriptions are registered through the
``CallbackRegister`` like every other callback kind.

Key behaviors (user-approved design constraints):

- **Reconnect with backoff.** The connection loop reconnects with exponential
  backoff (``reconnect_min_seconds`` doubling to ``reconnect_max_seconds``),
  resetting on a successful connection.
- **Subscription replay.** The subscription registry lives here, not in the
  client, so every (re)connect replays all active topic filters exactly once.
- **Publish-while-down raises.** Publishes are *not* buffered during an
  outage — :meth:`publish` raises :class:`DomovoyMqttNotConnectedError` so the
  app can decide. Use :meth:`wait_for_connection` to wait for (re)connection.
- **Wildcard dispatch.** Incoming messages are matched against every
  subscription's topic filter per the MQTT spec (``+`` / ``#``, see
  ``matching.py``), and each matching handler receives the *actual* topic.

Credentials (``username`` / ``password``) may be plain strings or
``SecretRef``s; they are resolved on every (re)connect so vault hot-reload
rotates broker credentials on the next reconnect without a restart.
"""

from __future__ import annotations

import asyncio
import ssl
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

import aiomqtt

from domovoy.core.configuration import get_main_config
from domovoy.core.logging import get_logger
from domovoy.core.services.mqtt.exceptions import (
    DomovoyMqttError,
    DomovoyMqttNotConnectedError,
)
from domovoy.core.services.mqtt.matching import (
    topic_matches_filter,
    validate_topic_filter,
    validate_topic_name,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from domovoy.core.configuration import MqttConfig

_logcore = get_logger(__name__)

#: Handler signature registered by the CallbackRegister: (subscription_id,
#: topic, payload) -> awaitable. The id is threaded through so the callback
#: instrumentation (times_called, history) attaches to the right registration.
MqttMessageHandler = Callable[[str, str, bytes], Awaitable[None]]


class MqttClientLike(Protocol):
    """Structural type for the aiomqtt client — the seam test fakes implement.

    Only the members MqttCore actually touches are declared, so an in-memory
    broker double can drive the full connect / message / disconnect lifecycle
    without a live broker.
    """

    @property
    def messages(self) -> AsyncIterator[Any]: ...

    async def subscribe(self, topic: str, qos: int = 0) -> Any: ...  # noqa: ANN401

    async def unsubscribe(self, topic: str) -> Any: ...  # noqa: ANN401

    async def publish(
        self,
        topic: str,
        payload: Any = None,  # noqa: ANN401
        qos: int = 0,
        retain: bool = False,  # noqa: FBT001, FBT002
    ) -> None: ...


#: Factory returning an async-context-managed client. Called on every
#: (re)connect attempt so credentials are re-resolved each time.
MqttClientFactory = Callable[[], AbstractAsyncContextManager[MqttClientLike]]


def _coerce_mqtt_secret(value: Any) -> Any:  # noqa: ANN401
    """Coerce the config mapping form ``{secret: <vault-key>}`` into a SecretRef.

    Plain strings and ``None`` pass through unchanged; already-constructed
    ``SecretRef`` instances pass through too (programmatic config / tests).
    """
    from domovoy.core.services.secrets.secret_ref import SecretRef  # noqa: PLC0415

    if value is None or isinstance(value, str | SecretRef):
        return value
    if isinstance(value, dict) and set(value.keys()) == {"secret"}:
        return SecretRef(value["secret"])
    msg = f"MQTT credential must be a string or {{secret: <key>}} mapping, got {type(value).__name__}"
    raise DomovoyMqttError(msg)


def _resolve_secret(value: Any) -> str | None:  # noqa: ANN401
    """Resolve a plain string or SecretRef to a plain string (or None)."""
    if value is None:
        return None
    from domovoy.core.services.secrets.secret_ref import SecretRef  # noqa: PLC0415

    if isinstance(value, SecretRef):
        return value.value
    return str(value)


@dataclass(kw_only=True)
class _MqttSubscription:
    id: str
    topic_filter: str
    qos: int
    handler: MqttMessageHandler


class MqttCore:
    """Engine-owned owner of the single shared MQTT broker connection.

    Constructed once from the ``mqtt:`` config block; ``start()`` launches the
    connection loop and ``stop()`` tears it down on engine shutdown. Apps never
    see the client — hot reload cannot leak or double-close it.
    """

    def __init__(
        self,
        config: MqttConfig,
        *,
        client_factory: MqttClientFactory | None = None,
    ) -> None:
        self._config = config
        self._username = _coerce_mqtt_secret(config.username)
        self._password = _coerce_mqtt_secret(config.password)
        self._client_factory: MqttClientFactory = client_factory or self._build_default_client
        self._subscriptions: dict[str, _MqttSubscription] = {}
        self._connected = asyncio.Event()
        self._client: MqttClientLike | None = None
        self._runner_task: asyncio.Task[None] | None = None
        self._stopping = False
        # Fire-and-forget tasks (message dispatch + ad-hoc subscribe calls) are
        # tracked so they are not garbage collected mid-flight.
        self._background_tasks: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Launch the connection loop. Must be called from a running event loop."""
        if self._runner_task is not None:
            return
        _logcore.info(
            "Starting MQTT service (broker {host}:{port}, client_id={client_id!r})",
            host=self._config.host,
            port=self._config.port,
            client_id=self._config.client_id,
        )
        self._stopping = False
        self._runner_task = asyncio.create_task(self._run(), name="mqtt-core-runner")

    async def stop(self) -> None:
        """Stop the connection loop. Idempotent; safe on engine shutdown."""
        self._stopping = True
        runner = self._runner_task
        self._runner_task = None
        if runner is not None:
            _logcore.info("Stopping MQTT service")
            runner.cancel()
            try:
                await runner
            except asyncio.CancelledError, Exception:  # noqa: S110 - teardown noise
                pass
        self._connected.clear()
        self._client = None

    # ------------------------------------------------------------------
    # Connection state
    # ------------------------------------------------------------------

    def is_connected(self) -> bool:
        return self._connected.is_set()

    async def wait_for_connection(self, timeout: float | None = None) -> bool:  # noqa: ASYNC109
        """Wait until the broker connection is (re-)established.

        Returns ``True`` once connected, or ``False`` when ``timeout`` seconds
        elapse first. With ``timeout=None`` it waits indefinitely.
        """
        if timeout is None:
            await self._connected.wait()
            return True
        try:
            await asyncio.wait_for(self._connected.wait(), timeout)
        except TimeoutError:
            return False
        return True

    # ------------------------------------------------------------------
    # Publish
    # ------------------------------------------------------------------

    async def publish(
        self,
        topic: str,
        payload: str | bytes | float | None,
        *,
        qos: int = 0,
        retain: bool = False,
    ) -> None:
        """Publish a payload to ``topic``.

        Raises :class:`DomovoyMqttNotConnectedError` while the broker
        connection is down (documented policy: no buffering during outages)
        and :class:`DomovoyMqttError` on broker-level publish failures.
        """
        validate_topic_name(topic)

        # Dry-run guard — a publish is a write. Fall back to False
        # when config is unavailable (test isolation), same as HttpCore.
        try:
            _dry_run = get_main_config().dry_run
        except Exception:
            _dry_run = False
        if _dry_run:
            _logcore.info(
                "DRY-RUN: would publish to MQTT topic {topic} (qos={qos}, retain={retain})",
                topic=topic,
                qos=qos,
                retain=retain,
            )
            return

        client = self._client
        if client is None or not self._connected.is_set():
            raise DomovoyMqttNotConnectedError(topic)

        try:
            await client.publish(topic, payload, qos=qos, retain=retain)
        except (aiomqtt.MqttError, OSError) as e:
            msg = f"MQTT publish to topic {topic!r} failed: {e}"
            raise DomovoyMqttError(msg) from e

    # ------------------------------------------------------------------
    # Subscription registry
    # ------------------------------------------------------------------

    def add_subscription(
        self,
        subscription_id: str,
        topic_filter: str,
        qos: int,
        handler: MqttMessageHandler,
    ) -> None:
        """Register a subscription; validates the filter and subscribes live.

        The registry is the source of truth for replay: on every (re)connect
        all active filters are re-subscribed, so a subscription added during an
        outage becomes live as soon as the connection returns.
        """
        validate_topic_filter(topic_filter)
        self._subscriptions[subscription_id] = _MqttSubscription(
            id=subscription_id,
            topic_filter=topic_filter,
            qos=qos,
            handler=handler,
        )
        if self._connected.is_set():
            self._spawn(self._subscribe_filter(topic_filter), name=f"mqtt-subscribe-{topic_filter}")

    def remove_subscription(self, subscription_id: str) -> None:
        """Remove a subscription; unsubscribes the filter when it was the last user."""
        subscription = self._subscriptions.pop(subscription_id, None)
        if subscription is None:
            return
        still_used = any(s.topic_filter == subscription.topic_filter for s in self._subscriptions.values())
        if not still_used and self._connected.is_set():
            self._spawn(
                self._unsubscribe_filter(subscription.topic_filter),
                name=f"mqtt-unsubscribe-{subscription.topic_filter}",
            )

    def _active_filters(self) -> dict[str, int]:
        """Return the distinct active topic filters mapped to their max QoS."""
        filters: dict[str, int] = {}
        for subscription in self._subscriptions.values():
            current = filters.get(subscription.topic_filter, -1)
            filters[subscription.topic_filter] = max(current, subscription.qos)
        return filters

    # ------------------------------------------------------------------
    # Connection loop
    # ------------------------------------------------------------------

    async def _run(self) -> None:
        backoff = self._config.reconnect_min_seconds
        while not self._stopping:
            try:
                async with self._client_factory() as client:
                    self._client = client
                    # Subscription replay: re-subscribe every active filter
                    # exactly once per (re)connect, BEFORE signalling connected
                    # so publishes racing the connect cannot observe a
                    # half-subscribed session.
                    for topic_filter, qos in self._active_filters().items():
                        await client.subscribe(topic_filter, qos=qos)
                    self._connected.set()
                    backoff = self._config.reconnect_min_seconds
                    _logcore.info(
                        "Connected to MQTT broker {host}:{port}",
                        host=self._config.host,
                        port=self._config.port,
                    )
                    async for message in client.messages:
                        self._dispatch_message(
                            str(message.topic),
                            self._payload_bytes(message.payload),
                        )
            except asyncio.CancelledError:
                raise
            except (aiomqtt.MqttError, OSError) as e:
                _logcore.warning(
                    "MQTT connection to {host}:{port} lost or failed ({error}); reconnecting in {backoff:.1f}s",
                    host=self._config.host,
                    port=self._config.port,
                    error=str(e),
                    backoff=backoff,
                )
            except Exception as e:
                # An unexpected error must not kill the loop: log it loudly and
                # keep reconnecting so a transient bug does not permanently
                # sever MQTT until a restart.
                _logcore.exception(
                    "Unexpected error in MQTT connection loop; reconnecting in {backoff:.1f}s",
                    e,
                    backoff=backoff,
                )
            finally:
                self._connected.clear()
                self._client = None

            if self._stopping:
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self._config.reconnect_max_seconds)

    @staticmethod
    def _payload_bytes(payload: object) -> bytes:
        if isinstance(payload, bytes):
            return payload
        if isinstance(payload, bytearray):
            return bytes(payload)
        if payload is None:
            return b""
        if isinstance(payload, str):
            return payload.encode("utf-8")
        return str(payload).encode("utf-8")

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    def _dispatch_message(self, topic: str, payload: bytes) -> None:
        for subscription in list(self._subscriptions.values()):
            if topic_matches_filter(subscription.topic_filter, topic):
                self._spawn(
                    self._invoke_handler(subscription, topic, payload),
                    name=f"mqtt-dispatch-{subscription.id}",
                )

    async def _invoke_handler(self, subscription: _MqttSubscription, topic: str, payload: bytes) -> None:
        # The handler is the instrumented app callback (RUNNING guard +
        # exception isolation live there); this belt-and-braces guard keeps a
        # broken handler from ever surfacing into the dispatch task set.
        try:
            await subscription.handler(subscription.id, topic, payload)
        except Exception as e:
            _logcore.exception(
                "Unhandled exception in MQTT handler for subscription {subscription_id} (topic {topic})",
                e,
                subscription_id=subscription.id,
                topic=topic,
            )

    async def _subscribe_filter(self, topic_filter: str) -> None:
        client = self._client
        if client is None:
            return
        qos = self._active_filters().get(topic_filter, 0)
        try:
            await client.subscribe(topic_filter, qos=qos)
        except (aiomqtt.MqttError, OSError) as e:
            # The registry still holds the filter, so the next reconnect will
            # replay it; log and move on.
            _logcore.warning(
                "MQTT subscribe to filter {topic_filter!r} failed ({error}); it will be replayed on reconnect",
                topic_filter=topic_filter,
                error=str(e),
            )

    async def _unsubscribe_filter(self, topic_filter: str) -> None:
        client = self._client
        if client is None:
            return
        try:
            await client.unsubscribe(topic_filter)
        except (aiomqtt.MqttError, OSError) as e:
            _logcore.warning(
                "MQTT unsubscribe from filter {topic_filter!r} failed ({error})",
                topic_filter=topic_filter,
                error=str(e),
            )

    def _spawn(self, coro: Awaitable[None], *, name: str) -> None:
        task = asyncio.ensure_future(coro)
        task.set_name(name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    # ------------------------------------------------------------------
    # Default (real) client factory
    # ------------------------------------------------------------------

    def _build_default_client(self) -> AbstractAsyncContextManager[MqttClientLike]:
        """Build a real ``aiomqtt.Client`` from config.

        Called on every (re)connect attempt so SecretRef credentials are
        re-resolved each time (vault hot-reload rotates them on reconnect).
        """
        tls_context: ssl.SSLContext | None = None
        if self._config.tls:
            tls_context = ssl.create_default_context(cafile=self._config.tls_ca_cert)
            if self._config.tls_insecure:
                tls_context.check_hostname = False
                tls_context.verify_mode = ssl.CERT_NONE

        return aiomqtt.Client(  # type: ignore[return-value]  # aiomqtt.Client satisfies MqttClientLike structurally
            hostname=self._config.host,
            port=self._config.port,
            username=_resolve_secret(self._username),
            password=_resolve_secret(self._password),
            identifier=self._config.client_id,
            keepalive=self._config.keepalive,
            tls_context=tls_context,
        )
