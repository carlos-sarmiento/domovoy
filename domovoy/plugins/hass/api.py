from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from enum import StrEnum

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, ConnectionClosedError

from domovoy.core.logging import get_logger

from .exceptions import (
    HassApiAuthenticationError,
    HassApiCommandError,
    HassApiConnectionError,
    HassApiParseError,
)
from .parsing import encode_message, parse_message
from .types import EntityID, HassData

_logcore = get_logger(__name__)
_messages_logcore = get_logger(f"{__name__}.messages")

EventListenerCallable = Callable[[str, HassData], Awaitable[None]]
TriggerListenerCallable = Callable[[int, HassData], Awaitable[None]]


class HassApiConnectionState(StrEnum):
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    DISCONNECTED = "DISCONNECTED"


# Reconnect backoff
_RECONNECT_INITIAL_DELAY: float = 1.0
_RECONNECT_MAX_DELAY: float = 60.0
_RECONNECT_BACKOFF_FACTOR: float = 2.0
# Number of consecutive authentication failures before giving up entirely.
# Authentication errors are not transient — a bad token will never succeed —
# so we surface a fatal error to the caller rather than retry forever.
_MAX_AUTH_FAILURES: int = 5
# Per-command timeout, seconds. Bounds how long a caller awaiting a queued
# command will block if the connection dies without resolving it.
_COMMAND_TIMEOUT: float = 60.0
# Keepalive: send a ping every _PING_INTERVAL seconds and drop the connection
# if no pong arrives within _PING_TIMEOUT.
_PING_INTERVAL: float = 20.0
_PING_TIMEOUT: float = 20.0
# Upper bound for a single incoming WebSocket frame. HA state
# snapshots for very large installs can be a few MB; 32 MB is generous while
# still preventing a single frame from exhausting memory.
_MAX_FRAME_SIZE: int = 32 * 1024 * 1024


class HassWebsocketApi:
    async def __dummy_callback(*_args: object, **_kwargs: object) -> None: ...

    def __init__(
        self,
        uri: str,
        access_token: str,
        connection_state_callback: Callable[[HassApiConnectionState], Awaitable[None]] | None = None,
        *,
        parse_datetimes: bool = True,
    ) -> None:
        self.__in_flight_ops: dict[int, tuple[HassData, asyncio.Future[HassData]]] = {}
        self.__event_callbacks: dict[int, EventListenerCallable | TriggerListenerCallable] = {}
        self.__connection_state_task: list[asyncio.Task[None]] = []
        self.__cmd_queue: asyncio.Queue[HassData] = asyncio.Queue()
        self.__current_op_id: int = 2
        self.__msg_receive_task: asyncio.Task[None] | None = None
        self.__msg_send_task: asyncio.Task[None] | None = None
        self.__is_running: bool = False
        # True once the connection is established and commands may be queued;
        # reset to False on teardown so __send_command fails fast.
        self.__is_connected: bool = False
        self.__uri: str = uri
        self.__access_token: str = access_token
        self.__connection_state_callback: Callable[[HassApiConnectionState], Awaitable[None]] = (
            connection_state_callback or self.__dummy_callback
        )
        self.__parse_datetimes: bool = parse_datetimes
        # Set by stop() to interrupt the connect/retry loop.
        self.__stop_event: asyncio.Event = asyncio.Event()

    def start(self) -> asyncio.Future[None]:
        _logcore.info("Starting Home Assistant API")
        future: asyncio.Future[None] = asyncio.get_event_loop().create_future()
        asyncio.get_event_loop().create_task(
            self._connect_and_listen(future),
            name="hass_api_connect_and_listen",
        )
        return future

    def __notify_connection_state_update(
        self,
        connection_state: HassApiConnectionState,
    ) -> None:
        _logcore.trace(
            "Notifying connection state update: `{state}`",
            state=connection_state,
        )
        task = asyncio.get_event_loop().create_task(
            self.__connection_state_callback(connection_state),  # type: ignore
            name="hass_api_connection_state_callback",
        )
        self.__connection_state_task.append(task)
        task.add_done_callback(self.__connection_state_task.remove)

    async def __sleep_or_stop(self, delay: float) -> None:
        """Sleep for ``delay`` seconds, returning early if stop() is called."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(delay):
                await self.__stop_event.wait()

    # Single underscore (not name-mangled): internal, but exercised directly by
    # the connection-state-machine regression tests.
    async def _connect_and_listen(self, future: asyncio.Future[None]) -> None:
        self.__is_running = True

        websocket: ClientConnection | None = None
        delay = _RECONNECT_INITIAL_DELAY
        auth_failures = 0

        while not self.__stop_event.is_set():
            try:
                websocket = await self.__connect_to_ha()
                self.__notify_connection_state_update(HassApiConnectionState.CONNECTING)
                self.__prep_for_connection()
                await self.__authenticate(
                    websocket=websocket,
                    access_token=self.__access_token,
                )
                # Successful connect resets the backoff for the next outage.
                delay = _RECONNECT_INITIAL_DELAY
                auth_failures = 0
                break
            except HassApiAuthenticationError as e:
                # Auth failure is not transient: a bad token will never succeed.
                # Close the (now useless) connection and give up after a few
                # attempts rather than hammering HA forever.
                await self.__close_websocket(websocket)
                websocket = None
                auth_failures += 1
                if auth_failures >= _MAX_AUTH_FAILURES:
                    _logcore.error(
                        "Authentication to Home Assistant failed {count} times. Giving up.",
                        count=auth_failures,
                    )
                    if not future.done():
                        future.set_exception(e)
                    self.__notify_connection_state_update(HassApiConnectionState.DISCONNECTED)
                    return
                _logcore.warning(
                    "Authentication to Home Assistant failed ({count}/{max}), retrying in {delay}s",
                    count=auth_failures,
                    max=_MAX_AUTH_FAILURES,
                    delay=delay,
                )
                await self.__sleep_or_stop(delay)
                delay = min(delay * _RECONNECT_BACKOFF_FACTOR, _RECONNECT_MAX_DELAY)
            except Exception:
                # Always close a partially-opened connection before retrying so
                # we never leak one socket per failed attempt.
                await self.__close_websocket(websocket)
                websocket = None
                _logcore.info(
                    "Connection failed, retrying in {delay}s",
                    delay=delay,
                )
                await self.__sleep_or_stop(delay)
                delay = min(delay * _RECONNECT_BACKOFF_FACTOR, _RECONNECT_MAX_DELAY)

        if self.__stop_event.is_set() or websocket is None:
            # stop() was called before we ever connected. Undo the running flag
            # and make sure the start() future resolves so the engine doesn't
            # hang.
            self.__is_running = False
            await self.__close_websocket(websocket)
            if not future.done():
                future.set_result(None)
            self.__notify_connection_state_update(HassApiConnectionState.DISCONNECTED)
            return

        try:
            future.set_result(None)

            self.__is_connected = True

            self.__msg_receive_task = asyncio.create_task(
                self.hass_message_receiver(websocket),
                name="hass_websocket_message_receiver",
            )
            self.__msg_send_task = asyncio.create_task(
                self.producer_handler(websocket),
                name="hass_websocket_message_sender",
            )

            self.__notify_connection_state_update(HassApiConnectionState.CONNECTED)

            completed, pending = await asyncio.wait(
                [self.__msg_receive_task, self.__msg_send_task],
                return_when=asyncio.FIRST_COMPLETED,
            )

            for task in completed:
                _logcore.trace("Task `{task}` completed", task=task)

            for task in pending:
                task.cancel()
                _logcore.trace("Task `{task}` is cancelled", task=task)

            _logcore.trace("Hass API Tasks have been cancelled.")

        except ConnectionClosed as e:
            _logcore.critical(e)
            _logcore.info("Disconnected from Home Assistant Websocket API")

            if not self.__is_running:
                if not future.done():
                    future.set_result(None)

            elif not future.done():
                future.set_exception(e)

        except Exception as e:
            _logcore.exception("Unhandled Exception in HassAPI Connection Loop")

            if not self.__is_running:
                if not future.done():
                    future.set_result(None)

            elif not future.done():
                future.set_exception(e)

        finally:
            # No more commands may be queued against this dead instance.
            self.__is_connected = False
            # Resolve-or-fail every queued and in-flight command so no awaiting
            # caller is left hanging forever.
            self.__fail_pending_commands(HassApiConnectionError())
            # Explicitly close the socket rather than relying on GC.
            await self.__close_websocket(websocket)
            self.__notify_connection_state_update(HassApiConnectionState.DISCONNECTED)

    def __fail_pending_commands(self, exc: BaseException) -> None:
        """Fail every in-flight and still-queued command with ``exc``."""
        for op_id in list(self.__in_flight_ops.keys()):
            _logcore.trace("Failing Pending Future with ID `{id}`", id=op_id)
            _, in_flight_future = self.__in_flight_ops.pop(op_id)
            if not in_flight_future.done():
                in_flight_future.set_exception(exc)

        # Anything still sitting in the outbound queue has an in-flight entry
        # that we just failed above; drain the queue so the sender doesn't try
        # to transmit into a dead socket.
        while True:
            try:
                self.__cmd_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def __close_websocket(self, websocket: ClientConnection | None) -> None:
        if websocket is None:
            return
        with contextlib.suppress(Exception):
            await websocket.close()

    def is_connected(self) -> bool:
        """Whether this instance's socket is live.

        Cleared the moment the connection dies, before the DISCONNECTED
        notification is handled, so a caller holding the connection lock can
        tell a dead socket from a slow Home Assistant.
        """
        return self.__is_connected

    def stop(self) -> None:
        if not self.__is_running:
            return

        _logcore.info("Stopping Home Assistant API")

        self.__is_running = False
        self.__is_connected = False
        # Interrupt the connect/retry loop even if we never connected.
        self.__stop_event.set()
        if self.__msg_receive_task and not self.__msg_receive_task.cancelled():
            self.__msg_receive_task.cancel()

        if self.__msg_send_task and not self.__msg_send_task.cancelled():
            self.__msg_send_task.cancel()

    async def hass_message_receiver(self, websocket: ClientConnection) -> None:
        try:
            async for message_raw in websocket:
                try:
                    message = parse_message(message_raw, parse_datetimes=self.__parse_datetimes)
                except HassApiParseError:
                    # A single malformed/non-text frame must not tear down the
                    # whole connection.
                    _logcore.warning("Received an unparseable message from Home Assistant. Ignoring...")
                    continue

                if "id" not in message or "type" not in message:
                    # Missing id/type would raise KeyError below and kill the
                    # receiver, disconnecting everything.
                    _logcore.warning(
                        "Received a message from Home Assistant without `id`/`type`. Ignoring: {message}",
                        message=message,
                    )
                    continue

                message_id: int = message["id"]  # type: ignore
                message_type = message["type"]
                _messages_logcore.trace(
                    "Received Message from Hass. ID: {id} Type: {type}: Message: {message}",
                    id=message_id,
                    type=message_type,
                    message=message_raw,
                )

                if message_type == "event":
                    if message_id not in self.__event_callbacks:
                        _logcore.warning(
                            "Received an Event without a registered Callback. Callback ID: `{id}`",
                            id=message_id,
                        )
                        continue

                    event_callback = self.__event_callbacks[message_id]

                    event: HassData = message["event"]  # type: ignore

                    event_type_or_subscription_id: str | int
                    data: HassData

                    if "event_type" in event:
                        event_type_or_subscription_id = event["event_type"]  # type: ignore
                        data = event["data"]  # type: ignore

                        _messages_logcore.trace(
                            "Calling Callback for event {event_type} with data {event_data}",
                            event_type=event_type_or_subscription_id,
                            event_data=data,
                        )

                        entity_id = data.get("entity_id", None)

                        _messages_logcore.trace(
                            f"Received from listener with id: {message_id} "
                            f"a `{event_type_or_subscription_id}` event for {entity_id}. {data}",
                        )

                    elif "variables" in event:
                        event_type_or_subscription_id = message_id
                        data = event["variables"].get("trigger", {})  # type: ignore

                        _messages_logcore.trace(
                            "Calling Callback for trigger with data {trigger_data}",
                            trigger_data=data,
                        )
                    else:
                        # Neither an event nor a trigger payload. Skip rather
                        # than dispatching stale loop-variable data to the wrong
                        # callback or raising NameError.
                        _logcore.warning(
                            "Received an event message with no `event_type`/`variables`. Ignoring: {event}",
                            event=event,
                        )
                        continue

                    try:
                        await asyncio.wait_for(
                            event_callback(event_type_or_subscription_id, data),  # type: ignore
                            timeout=5,
                        )
                    except asyncio.exceptions.CancelledError:
                        _logcore.trace(
                            "Cancelled Error for callback to Message ID: `{id}`",
                            id=message_id,
                        )

                    except TimeoutError:
                        _logcore.trace(
                            "Timeout Error for callback to Message ID: `{id}`",
                            id=message_id,
                        )

                    except Exception as e:
                        _logcore.exception(
                            f"{event_callback.__name__} {event_callback.__class__}",
                            e,
                        )
                        raise

                    continue

                if message_id not in self.__in_flight_ops:
                    _logcore.warning(
                        "Received a response for ID {id} that does not have an in-flight command. Ignoring...",
                        id=message_id,
                    )
                    continue

                (cmd, future) = self.__in_flight_ops[message_id]
                self.__in_flight_ops.pop(message_id)

                if future.done():
                    if self.__is_running:
                        _logcore.warning(
                            "Received a response for a finished future. ID: `{id}`. Future: `{future}`",
                            id=message_id,
                            future=future,
                        )

                    continue

                if "error" in message:
                    error = message["error"]
                    future.set_exception(
                        HassApiCommandError(
                            command_id=message["id"],  # type: ignore
                            code=error["code"],  # type: ignore
                            message=error["message"],  # type: ignore
                            full_response=message,
                            original_command=cmd,
                        ),
                    )
                    continue

                if "success" in message and message["success"] is False:
                    future.set_exception(
                        HassApiCommandError(
                            command_id=message["id"],  # type: ignore
                            code=-1,
                            message="Command Failed but Home Assistant did not send an specific error message",
                            full_response=message,
                            original_command=cmd,
                        ),
                    )
                    # Do not fall through to set_result — that would raise
                    # InvalidStateError and tear down the connection.
                    continue

                future.set_result(message)

        except asyncio.CancelledError:
            _logcore.trace("hass_message_receiver() was cancelled")
            return

        except Exception as e:
            _logcore.exception("Failure on Hass API Receiver:", e)
            return

    async def producer_handler(self, websocket: ClientConnection) -> None:
        try:
            while True:
                # Block until a command is queued, delivering immediately with
                # no polling latency and idling silently otherwise.
                message = await self.__cmd_queue.get()
                message_id: int = message["id"]  # type: ignore
                try:
                    encoded_message = encode_message(message)
                    _logcore.trace("Sending message to hass")
                    await websocket.send(encoded_message, text=True)
                except HassApiParseError as e:
                    # The op may already have been cleaned up by teardown racing
                    # the send loop; guard the lookup so a stale id doesn't kill
                    # the sender task.
                    in_flight = self.__in_flight_ops.pop(message_id, None)
                    if in_flight is not None:
                        _cmd, future = in_flight
                        if not future.done():
                            future.set_exception(e)

        except asyncio.CancelledError:
            return

        except ConnectionClosedError as e:
            _logcore.trace("Failure on Hass API Sender:", e)
            return

        except Exception as e:
            _logcore.exception("Failure on Hass API Sender:", e)
            return

    async def __authenticate(
        self,
        websocket: ClientConnection,
        access_token: str,
    ) -> None:
        _logcore.info("Authenticating with Home Assistant")
        initial_message = await websocket.recv()
        initial_message = parse_message(initial_message, parse_datetimes=self.__parse_datetimes)

        if initial_message["type"] != "auth_required":
            raise HassApiCommandError(
                command_id=0,
                code=-1,
                message="Did not receive auth_required_message from Home Assistant API",
                full_response=initial_message,
                original_command={},
            )

        await websocket.send(
            encode_message({"type": "auth", "access_token": access_token}),
            text=True,
        )

        auth_response = await websocket.recv()
        auth_response = parse_message(auth_response, parse_datetimes=self.__parse_datetimes)

        if auth_response["type"] == "auth_ok":
            _logcore.info("Authenticated with Home Assistant")
        else:
            raise HassApiAuthenticationError

    def __connect_to_ha(
        self,
    ) -> connect:
        uri = f"{self.__uri.removesuffix('/')}/api/websocket"

        if not uri.startswith("wss://"):
            # The long-lived access token (and all entity data) is transmitted
            # over this connection; an unencrypted scheme leaks it.
            _logcore.warning(
                "Connecting to Home Assistant over an insecure WebSocket URL ({uri}). "
                "The access token and all entity data are transmitted in cleartext. "
                "Use a `wss://` URL whenever the connection crosses an untrusted network.",
                uri=uri,
            )

        _logcore.info("Connecting to Home Assistant Websocket API {uri}", uri=uri)
        return connect(
            uri=uri,
            # Bound a single frame so one oversized message can't exhaust
            # memory.
            max_size=_MAX_FRAME_SIZE,
            # Actively detect half-open connections: ping periodically and drop
            # the connection if no pong arrives, which surfaces a DISCONNECTED
            # notification and triggers reconnect.
            ping_interval=_PING_INTERVAL,
            ping_timeout=_PING_TIMEOUT,
        )

    def __prep_for_connection(self) -> None:
        self.__cmd_queue = asyncio.Queue()
        self.__in_flight_ops = {}
        self.__event_callbacks = {}

    # Home Assistant API Below

    async def __send_command(
        self,
        command: HassData,
        on_register: Callable[[int], None] | None = None,
    ) -> HassData:
        _logcore.trace("Queueing Command to HA: {command}", command=command)

        future: asyncio.Future[HassData] = asyncio.get_event_loop().create_future()

        if not self.__is_connected:
            # Fail fast rather than orphaning a future that will never resolve
            # (its in-flight entry would be wiped by __prep_for_connection or
            # never sent on a dead instance).
            future.set_exception(HassApiConnectionError())
            return await future

        # asyncio is single-threaded: the id increment and registration below
        # run without interruption, so no lock is needed. The real hazard the
        # old comment hinted at was the queue being wiped on reconnect,
        # which the connection guard above now prevents.
        command["id"] = self.__current_op_id
        self.__in_flight_ops[command["id"]] = (command, future)
        self.__current_op_id += 1

        # Give subscribers a chance to register their event callback under the
        # command id *before* the command is queued/sent. HA reuses this id for
        # every subsequent event, so registering here (rather than after the
        # response arrives) closes the race where early events are discarded.
        if on_register is not None:
            on_register(command["id"])  # type: ignore[arg-type]

        self.__cmd_queue.put_nowait(command)

        try:
            # Bound the wait so a caller is never left hanging forever if the
            # connection dies without resolving this command.
            async with asyncio.timeout(_COMMAND_TIMEOUT):
                return await future
        except TimeoutError as e:
            self.__in_flight_ops.pop(command["id"], None)
            _logcore.warning(
                "Command to Home Assistant timed out after {timeout}s: {command}",
                timeout=_COMMAND_TIMEOUT,
                command=command,
            )
            raise HassApiConnectionError from e

    async def ping(self) -> bool:
        response = await self.__send_command({"type": "ping"})
        return response["type"] == "pong"

    async def subscribe_events(
        self,
        callback: Callable[[str, HassData], Awaitable[None]],
        event_type: str | None = None,
    ) -> int:
        _logcore.trace(
            "Calling subscribe_event with event: {event_type}",
            event_type=event_type,
        )

        cmd: HassData = {"type": "subscribe_events"}

        if event_type is not None:
            cmd["event_type"] = event_type

        registered_id: int | None = None

        def register(command_id: int) -> None:
            nonlocal registered_id
            registered_id = command_id
            self.__event_callbacks[command_id] = callback

        try:
            response = await self.__send_command(cmd, on_register=register)
        except Exception:
            # Subscription failed — undo the pre-registration so we don't leak a
            # callback for an id HA never accepted.
            if registered_id is not None:
                self.__event_callbacks.pop(registered_id, None)
            raise

        _logcore.trace(
            "Received Response for subscribe_event call for event: {event_type}. Response: {response}",
            event_type=event_type,
            response=response,
        )
        return response["id"]  # type: ignore

    async def subscribe_trigger(
        self,
        callback: Callable[[int, HassData], Awaitable[None]],
        trigger: HassData,
    ) -> int:
        _logcore.trace(
            "Calling subscribe_trigger with trigger: {trigger}",
            trigger=trigger,
        )

        cmd: HassData = {"type": "subscribe_trigger", "trigger": trigger}  # pyright: ignore[reportAssignmentType]

        registered_id: int | None = None

        def register(command_id: int) -> None:
            nonlocal registered_id
            registered_id = command_id
            self.__event_callbacks[command_id] = callback

        try:
            response = await self.__send_command(cmd, on_register=register)
        except Exception:
            # Subscription failed — undo the pre-registration so we don't leak a
            # callback for an id HA never accepted.
            if registered_id is not None:
                self.__event_callbacks.pop(registered_id, None)
            raise

        _logcore.trace(
            "Received Response for subscribe_trigger call for event: {trigger}. Response: {response}",
            trigger=trigger,
            response=response,
        )
        return response["id"]  # type: ignore

    async def unsubscribe_events(self, subscription_id: int) -> bool:
        _logcore.trace(
            "Calling unsubscribe_events with subscription_id: {subscription_id}",
            subscription_id=subscription_id,
        )
        response = await self.__send_command(
            {"type": "unsubscribe_events", "subscription": subscription_id},
        )

        _logcore.trace(
            "Received Response for unsubscribe_events call for subscription_id: {subscription_id}."
            " Response: {response}",
            subscription_id=subscription_id,
            response=response,
        )

        if response["success"] is True:
            self.__event_callbacks.pop(subscription_id, None)
            return True

        return False

    async def fire_event(
        self,
        event_type: str,
        event_data: HassData | None = None,
    ) -> HassData:
        _logcore.trace(
            "Calling fire_event with event: {event_type} and data: {event_data}",
            event_type=event_type,
            event_data=event_data,
        )

        cmd: HassData = {"type": "fire_event", "event_type": event_type}

        if event_data is not None:
            cmd["event_data"] = event_data  # pyright: ignore[reportArgumentType]

        response = await self.__send_command(cmd)

        _logcore.trace(
            "Received Response for fire_event call for event: {event_type} and data: {event_data}."
            " Response: {response}",
            event_type=event_type,
            event_data=event_data,
            response=response,
        )

        return response["result"]  # type: ignore

    async def call_service(
        self,
        *,
        domain: str,
        service: str,
        service_data: HassData | None = None,
        entity_id: EntityID | list[EntityID] | None = None,
        area_id: str | list[str] | None = None,
        floor_id: str | list[str] | None = None,
        device_id: str | list[str] | None = None,
        label_id: str | list[str] | None = None,
        return_response: bool = False,
    ) -> HassData | None:
        _logcore.trace(
            f"Calling call_service for {domain}.{service}",
            domain=domain,
            service=service,
        )

        cmd: HassData = {
            "type": "call_service",
            "domain": domain,
            "service": service,
            "return_response": return_response,
        }

        if service_data is not None:
            cmd["service_data"] = service_data  # pyright: ignore[reportArgumentType]

        # Build target dict from any combination of entity_id / area_id /
        # floor_id / device_id / label_id.  HA expands all of them server-side
        # so we just forward whichever ones are provided.
        target: dict[str, object] = {}
        if entity_id is not None:
            target["entity_id"] = entity_id
        if area_id is not None:
            target["area_id"] = area_id
        if floor_id is not None:
            target["floor_id"] = floor_id
        if device_id is not None:
            target["device_id"] = device_id
        if label_id is not None:
            target["label_id"] = label_id
        if target:
            cmd["target"] = target  # type: ignore

        response = await self.__send_command(cmd)

        _logcore.trace(
            "Received Response for call_service call for {domain}.{service}: {response}",
            domain=domain,
            service=service,
            response=response,
        )
        return response["result"]  # type: ignore

    async def get_states(
        self,
    ) -> list[HassData]:
        response = await self.__send_command(
            {
                "type": "get_states",
            },
        )

        return response["result"]  # type: ignore

    async def get_services(
        self,
    ) -> HassData:
        response = await self.__send_command(
            {
                "type": "get_services",
            },
        )

        return response["result"]  # type: ignore

    async def list_registry(self, registry_command: str) -> list[HassData]:
        """Fetch a registry list (areas/floors/labels/devices/entities).

        ``registry_command`` is a HA WS command such as
        ``config/area_registry/list``. The response ``result`` is always a list
        of registry entries.
        """
        response = await self.__send_command({"type": registry_command})
        return response["result"]  # type: ignore

    async def search_related(
        self,
        item_type: str,
        item_id: str,
    ) -> HassData:
        response = await self.__send_command(
            {
                "type": "search/related",
                "item_type": item_type,
                "item_id": item_id,
            },
        )

        return response["result"]  # type: ignore

    async def render_template(
        self,
        template: str,
        variables: HassData | None = None,
    ) -> HassData:
        """One-shot template render via subscribe_render_template.

        Subscribes to the template, captures the first event result, and immediately
        unsubscribes. Returns the parsed result value from the event.

        Args:
            template: The Jinja2 template string to render.
            variables: Optional variables dict to pass to the template.

        Returns:
            The rendered result value from the first event (typically a string, number, bool, etc.).

        """
        _logcore.trace(
            "Calling render_template with template: {template}, variables: {variables}",
            template=template,
            variables=variables,
        )

        cmd: HassData = {
            "type": "subscribe_render_template",
            "template": template,
        }

        if variables is not None:
            cmd["variables"] = variables  # pyright: ignore[reportArgumentType]

        result_future: asyncio.Future[HassData] = asyncio.get_event_loop().create_future()
        registered_id: int | None = None

        async def capture_first_result(_subscription_id: int, event_data: HassData) -> None:
            nonlocal registered_id
            # Capture the first result and immediately unsubscribe
            if not result_future.done():
                result_future.set_result(event_data)
            # Request unsubscribe (render_template is a subscription
            # that sends one event then must be unsubscribed for one-shot use).
            if registered_id is not None:
                await self.unsubscribe_render_template(registered_id)

        def register(command_id: int) -> None:
            nonlocal registered_id
            registered_id = command_id
            self.__event_callbacks[command_id] = capture_first_result

        try:
            response = await self.__send_command(cmd, on_register=register)
        except Exception:
            # Subscription failed — undo the pre-registration.
            if registered_id is not None:
                self.__event_callbacks.pop(registered_id, None)
            raise

        _logcore.trace(
            "Received Response for render_template call. Response: {response}",
            response=response,
        )

        # Wait for the first event result
        return await result_future

    async def subscribe_render_template(
        self,
        callback: Callable[[int, HassData], Awaitable[None]],
        template: str,
        variables: HassData | None = None,
    ) -> int:
        """Subscribe to template re-renders.

        Args:
            callback: Async function to call on each template re-render event.
                     Receives subscription_id and event_data as arguments.
            template: The Jinja2 template string to render.
            variables: Optional variables dict to pass to the template.

        Returns:
            Subscription ID that can be used to cancel the subscription.

        """
        _logcore.trace(
            "Calling subscribe_render_template with template: {template}, variables: {variables}",
            template=template,
            variables=variables,
        )

        cmd: HassData = {
            "type": "subscribe_render_template",
            "template": template,
        }

        if variables is not None:
            cmd["variables"] = variables  # pyright: ignore[reportArgumentType]

        registered_id: int | None = None

        def register(command_id: int) -> None:
            nonlocal registered_id
            registered_id = command_id
            self.__event_callbacks[command_id] = callback

        try:
            response = await self.__send_command(cmd, on_register=register)
        except Exception:
            # Subscription failed — undo the pre-registration.
            if registered_id is not None:
                self.__event_callbacks.pop(registered_id, None)
            raise

        _logcore.trace(
            "Received Response for subscribe_render_template call. Response: {response}",
            response=response,
        )
        return response["id"]  # type: ignore

    async def unsubscribe_render_template(self, subscription_id: int) -> bool:
        """Unsubscribe from a render_template subscription.

        Args:
            subscription_id: The subscription ID to cancel.

        Returns:
            True if unsubscription was successful.

        """
        _logcore.trace(
            "Calling unsubscribe_render_template with subscription_id: {subscription_id}",
            subscription_id=subscription_id,
        )
        response = await self.__send_command(
            {"type": "unsubscribe_render_template", "subscription": subscription_id},
        )

        _logcore.trace(
            "Received Response for unsubscribe_render_template call for subscription_id: {subscription_id}."
            " Response: {response}",
            subscription_id=subscription_id,
            response=response,
        )

        if response.get("success") is True:
            self.__event_callbacks.pop(subscription_id, None)
            return True

        return False

    async def get_config(self) -> HassData:
        """Fetch the Home Assistant core configuration via the ``get_config`` WS command.

        Returns the configuration dict with keys like latitude, longitude, elevation,
        unit_system, time_zone, version, location_name, currency, country, language.
        """
        response = await self.__send_command(
            {
                "type": "get_config",
            },
        )

        return response["result"]  # type: ignore

    async def send_command(self, command_type: str, command_args: HassData) -> HassData | list[HassData]:
        command = command_args | {"type": command_type}

        response = await self.__send_command(
            command,
        )

        return response["result"]  # type: ignore
