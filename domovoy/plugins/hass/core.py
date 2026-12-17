from __future__ import annotations

import asyncio
import datetime
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, ParamSpec

from domovoy.applications.types import Interval
from domovoy.core.configuration import get_main_config
from domovoy.core.logging import get_logger
from domovoy.core.services.event_listener import EventListener
from domovoy.core.services.service import DomovoyService, DomovoyServiceResources
from domovoy.core.task_utils import run_and_forget_task
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id

from .api import HassApiConnectionState, HassWebsocketApi
from .config import HaCoreConfig
from .exceptions import HassApiCommandError, HassApiConnectionError
from .registry import Area, Device, EntityRegistryEntry, Floor, Label
from .types import EntityID, HassData, PrimitiveHassValue

_logcore = get_logger(__name__)

P = ParamSpec("P")


@dataclass(frozen=True)
class EntityState:
    entity_id: EntityID
    state: PrimitiveHassValue
    last_changed: datetime.datetime
    last_updated: datetime.datetime
    raw_data: HassData
    attributes: HassData = field(default_factory=dict)
    context: HassData = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EntityState:
        return EntityState(
            entity_id=get_type_instance_for_entity_id(data["entity_id"]),
            state=data["state"],
            last_changed=data["last_changed"],
            last_updated=data["last_updated"],
            attributes=data["attributes"],
            context=data["context"],
            raw_data=data,
        )

    def to_dict(self) -> HassData:
        return self.raw_data

    def get_time_in_current_state(self) -> datetime.timedelta:
        now = datetime.datetime.now(tz=datetime.UTC)
        return now - self.last_changed

    def has_been_in_state_for_at_least(
        self,
        target_states: PrimitiveHassValue | Sequence[PrimitiveHassValue],
        interval: Interval,
    ) -> bool:
        if not interval.is_valid():
            raise ValueError("Hours, minutes and seconds cannot be all zero")

        entity_state = self.state

        target_states = (
            list(target_states)
            if isinstance(target_states, Sequence) and not isinstance(target_states, str)
            else [target_states]
        )

        if entity_state not in target_states:
            return False

        duration = interval.to_timedelta()
        now = datetime.datetime.now(tz=datetime.UTC)
        minimum_time = self.last_changed + duration

        _logcore.trace(
            "hass_been_in_state_calculation {vals}",
            vals={
                "entity_id": self.entity_id,
                "target_states": target_states,
                "duration": duration,
                "now": now.isoformat(),
                "last_changed": self.last_changed.isoformat(),
                "minimum_time": minimum_time.isoformat(),
                "return_value": now >= minimum_time,
            },
        )

        return now >= minimum_time

    def has_been_in_current_state_for_at_least(
        self,
        interval: Interval,
    ) -> bool:
        return self.has_been_in_state_for_at_least(self.state, interval)


# Upper bound on how long the reconnect gate waits for HA to finish booting
# before starting apps anyway. 5 minutes at 0.5s intervals.
_HASS_UP_WAIT_ITERATIONS: int = 600
_HASS_UP_WAIT_INTERVAL: float = 0.5


# Registry cache configuration. Each entry maps a logical registry
# name to the HA WS list command that primes it and the firehose event that
# invalidates it. HA delivers these `*_registry_updated` events over the
# all-events subscription we already hold, so no extra subscription is needed —
# we only need to re-fetch the affected registry when one fires.
_REGISTRY_NAMES: tuple[str, ...] = ("area", "floor", "label", "device", "entity")
_REGISTRY_LIST_COMMANDS: dict[str, str] = {
    "area": "config/area_registry/list",
    "floor": "config/floor_registry/list",
    "label": "config/label_registry/list",
    "device": "config/device_registry/list",
    "entity": "config/entity_registry/list",
}
# Maps the firehose event type back to the registry it invalidates.
_REGISTRY_EVENT_TO_NAME: dict[str, str] = {
    "area_registry_updated": "area",
    "floor_registry_updated": "floor",
    "label_registry_updated": "label",
    "device_registry_updated": "device",
    "entity_registry_updated": "entity",
}


class HassCore(DomovoyService):
    __event_publisher: EventListener
    __hass_api: HassWebsocketApi
    __entity_state_cache: dict[EntityID, EntityState]
    __state_subscription_id: int | None = None
    __start_future: asyncio.Future[None] | None = None
    __resources: DomovoyServiceResources
    __is_running: bool = False
    # Live WebSocket connection state (distinct from __is_running, which only
    # tracks whether the engine has been start()ed). Toggled by the
    # connected/disconnected handlers so is_connected() reflects reality during
    # an outage/reconnect window rather than staying True for the whole run.
    __is_connected: bool = False
    __reload_reason: Literal["init", "hass_restart", "disconnected"] | None = "init"
    # Serializes all connection-state handling so CONNECTED and DISCONNECTED
    # handlers never interleave and start apps twice / after stop.
    __connection_lock: asyncio.Lock
    # Guards against stale notifications from a superseded api instance.
    __connection_generation: int
    # Shared HA service-definition cache so every app doesn't re-fetch the full
    # catalog on its own. Invalidated on reconnect.
    __cached_service_definitions: HassData | None = None
    # Single-flight guard for the shared cache. App initialization is highly
    # concurrent; without this lock every app that observes an empty cache can
    # send its own get_services command before the first response arrives.
    __service_definitions_lock: asyncio.Lock
    # Cached registry snapshots. Keyed by registry id (area_id,
    # floor_id, label_id, device id, EntityID). Primed on connect, refreshed by
    # the corresponding `*_registry_updated` event, and re-fetched on reconnect.
    # A registry starts as None (never fetched); a failed refresh keeps the last
    # good snapshot rather than corrupting it.
    __registry_areas: dict[str, Area] | None = None
    __registry_floors: dict[str, Floor] | None = None
    __registry_labels: dict[str, Label] | None = None
    __registry_devices: dict[str, Device] | None = None
    __registry_entities: dict[EntityID, EntityRegistryEntry] | None = None
    # registry refreshes are single-flight per registry. A refresh
    # requested while one runs marks the registry dirty for one trailing pass.
    __registry_refresh_running: set[str]
    __registry_refresh_dirty: set[str]
    # Cached HA core config. Primed on connect, refreshed by the
    # `core_config_updated` event, and re-fetched on reconnect. Starts as None
    # (never fetched); a failed refresh keeps the last good snapshot.
    __ha_core_config: HaCoreConfig | None = None

    def __init__(
        self,
        resources: DomovoyServiceResources,
        event_publisher: EventListener,
    ) -> None:
        super().__init__(resources)
        self.__entity_state_cache = {}
        self.__event_publisher = event_publisher
        self.__resources = resources
        self.__connection_lock = asyncio.Lock()
        self.__service_definitions_lock = asyncio.Lock()
        self.__connection_generation = 0
        self.__registry_refresh_running = set()
        self.__registry_refresh_dirty = set()

    async def __is_hass_up(self) -> bool:
        try:
            is_hass_up_state = await self.send_raw_command("servent/hass-state", {})
            return is_hass_up_state["is_hass_up"]  # type: ignore
        except HassApiCommandError as e:
            # The command is also absent while ServEnts is still loading.
            # Probe HA itself rather than confusing startup with an installation
            # that intentionally does not use ServEnts. Do not use cached config:
            # its startup state changes without a core_config_updated event.
            if getattr(e, "code", None) == "unknown_command":
                try:
                    config = await self.__hass_api.get_config()
                    return config.get("state") == "RUNNING"
                except HassApiCommandError, HassApiConnectionError:
                    return False
            return False
        except HassApiConnectionError:
            # The connection dropped again while probing. Report not-up; the
            # caller must not let this exception kill the notification task.
            return False

    def __connection_state_callback_for(
        self,
        generation: int,
    ) -> Callable[[HassApiConnectionState], Awaitable[None]]:
        """Bind the current connection generation into the api callback.

        Each api instance gets its own generation. Notifications from a
        superseded instance are ignored so a dropped-then-replaced connection
        can't drive the handler for a stale api.
        """

        async def callback(connection_state: HassApiConnectionState) -> None:
            await self.__connection_state_updated(connection_state, generation)

        return callback

    async def __connection_state_updated(
        self,
        connection_state: HassApiConnectionState,
        generation: int,
    ) -> None:
        # Serialize every connection-state transition. Without this, a
        # DISCONNECTED during a slow CONNECTED handler (the __is_hass_up wait can
        # take 5 minutes) would run concurrently and could start apps twice or
        # after they were stopped.
        async with self.__connection_lock:
            if generation != self.__connection_generation:
                _logcore.trace(
                    "Ignoring `{state}` notification from superseded connection (generation {gen}, current {current})",
                    state=connection_state,
                    gen=generation,
                    current=self.__connection_generation,
                )
                return

            if connection_state == HassApiConnectionState.CONNECTED:
                await self.__handle_connected()
            elif connection_state == HassApiConnectionState.DISCONNECTED:
                await self.__handle_disconnected()

    async def __handle_connected(self) -> None:
        _logcore.info(
            "Subscribing to all events from Home Assistant. Is Running: {is_running}. Reload Reason: {reason}",
            is_running=self.__is_running,
            reason=self.__reload_reason,
        )
        # A fresh connection invalidates any cached service definitions
        # and the cached HA core config.
        self.__cached_service_definitions = None
        self.__ha_core_config = None
        self.__state_subscription_id = await self.__hass_api.subscribe_events(
            self.__all_events_callback,
        )
        # The subscription is live — the connection is usable now.
        self.__is_connected = True

        # Re-prime the registry snapshots on every (re)connect so area/floor/
        # label/device/entity data reflects anything that changed while we were
        # disconnected. Subscription is already live above, so any
        # `*_registry_updated` events that fire during/after this refresh are
        # handled by __all_events_callback.
        await self.__refresh_all_registries()

        # Prime the HA core config the same way: the live
        # subscription means any `core_config_updated` that fires during/after
        # this refresh is handled by __all_events_callback.
        await self.__refresh_ha_core_config()

        if not self.__is_running:
            return

        if self.__reload_reason == "init":
            if not await self.__wait_for_hass_up():
                return
            await self.setup()
            self.__reload_reason = None
            return

        # Both an unexpected disconnect and a missed `homeassistant_started`
        # recover the same way: wait for HA to be up, then start apps.
        # Handling "hass_restart" here means a healthy reconnect always restarts
        # apps even if the `homeassistant_started` event was never delivered.
        if self.__reload_reason in ("disconnected", "hass_restart"):
            if not await self.__wait_for_hass_up():
                # The socket died mid-wait. Leave the reload reason set: the
                # queued DISCONNECTED reconnects, and that connection starts
                # the apps.
                return
            await self.start_apps()
            self.__reload_reason = None

    async def __wait_for_hass_up(self) -> bool:
        """Wait (bounded) for HA to finish starting.

        Returns False when the connection dropped while waiting. Every probe on
        a dead socket fails instantly, so without this check the loop burned
        its full 5 minutes while the reconnect sat queued behind the
        connection lock.
        """
        is_hass_up = await self.__is_hass_up()
        if is_hass_up:
            return True

        _logcore.info("Waiting to make sure HA is fully initialized (max 5 minutes wait)")
        count = 0
        while not is_hass_up and count < _HASS_UP_WAIT_ITERATIONS:
            if not self.__hass_api.is_connected():
                _logcore.warning("Connection to Home Assistant dropped while waiting for it to start; reconnecting")
                return False
            await asyncio.sleep(_HASS_UP_WAIT_INTERVAL)  # We are waiting for HASS to fully start
            is_hass_up = await self.__is_hass_up()
            count += 1

        if not is_hass_up:
            _logcore.warning("Home Assistant is not up yet. Continuing Initialization")
        return True

    async def __handle_disconnected(self) -> None:
        # No longer connected; reflect it immediately so is_connected() consumers
        # (healthz, failure notifications, startup summary, shell, MCP) don't
        # report a healthy socket during the outage/reconnect window.
        self.__is_connected = False
        # The api's own connect/retry loop only covers the initial connect; once
        # an established connection drops it emits DISCONNECTED and stops. Stop()
        # is idempotent, so calling it here is safe, and reconnection is driven
        # by creating a fresh api instance below.
        self.__hass_api.stop()

        if self.__is_running and self.__reload_reason is None:
            _logcore.warning("Unexpected Disconnection from Home Assistant")
            self.__reload_reason = "disconnected"
            await self.__resources.stop_dependent_apps_callback()

        if self.__is_running:
            self.__connect_to_hass()

    async def __start_apps_on_hass_started(self) -> None:
        # A CONNECTED handler may already be waiting for HA. Share its lock so
        # the started event cannot initialize apps a second time concurrently.
        async with self.__connection_lock:
            if self.__reload_reason == "hass_restart" and self.__hass_api.is_connected():
                await self.start_apps()
                self.__reload_reason = None

    async def start_apps(self) -> None:
        await self.setup()
        await self.__resources.start_dependent_apps_callback()

    async def __stop_dependent_apps(self) -> None:
        # Thin coroutine wrapper so the callback can be handed to
        # run_and_forget_task (which requires a Coroutine, not a bare
        # Awaitable).
        await self.__resources.stop_dependent_apps_callback()

    async def setup(self) -> None:
        _logcore.info("Loading state for all entities in Home Assistant")
        starting_states = await self.__hass_api.get_states()

        snapshot_ids: set[EntityID] = set()
        for state in starting_states:
            entity_id = get_type_instance_for_entity_id(state["entity_id"])  # type: ignore
            snapshot_ids.add(entity_id)
            # Merge with the same last_updated guard used for live events so a
            # stale snapshot never clobbers a newer state that arrived via the
            # all-events subscription between snapshot generation and now.
            self.__merge_entity_state(entity_id, EntityState.from_dict(state))

        # Evict entities that vanished from HA while we were disconnected (or
        # across an HA restart); otherwise they linger in the cache forever as
        # ghosts.
        for stale_id in self.__entity_state_cache.keys() - snapshot_ids:
            _logcore.debug(
                "Evicting entity `{entity_id}` absent from HA state snapshot",
                entity_id=stale_id,
            )
            self.__pop_entity_state_cache(stale_id)

        if self.__start_future is not None and not self.__start_future.done():
            self.__start_future.set_result(None)

    def __merge_entity_state(self, entity_id: EntityID, new_entity_data: EntityState) -> None:
        """Update the cache only when the incoming state is not older."""
        existing = self.__entity_state_cache.get(entity_id)
        if existing is not None and existing.last_updated > new_entity_data.last_updated:
            _logcore.trace(
                "Skipping snapshot merge for {entity_id}: cached state is newer ({cached} > {incoming})",
                entity_id=entity_id,
                cached=existing.last_updated.isoformat(),
                incoming=new_entity_data.last_updated.isoformat(),
            )
            return
        self.__update_entity_state_cache(entity_id, new_entity_data)

    def start(self) -> asyncio.Future[None]:
        _logcore.info("Starting HassCore")
        self.__is_running = True
        self.__connect_to_hass()
        self.__start_future = asyncio.get_event_loop().create_future()

        return self.__start_future

    def __connect_to_hass(self) -> None:
        # Bump the generation so notifications from any prior api instance are
        # ignored by the state handler.
        self.__connection_generation += 1
        self.__hass_api = HassWebsocketApi(
            self.__resources.config["hass_url"],
            self.__resources.config["hass_access_token"],
            self.__connection_state_callback_for(self.__connection_generation),
        )
        self.__hass_api.start()

    async def stop(self) -> None:
        _logcore.info("Stopping HassCore")
        self.__is_running = False
        self.__is_connected = False
        if self.__state_subscription_id is not None:
            try:
                async with asyncio.timeout(10):
                    await self.__hass_api.unsubscribe_events(
                        self.__state_subscription_id,
                    )

            except TimeoutError:
                _logcore.warning("Failed to gracefully unsubscribe from HA")

        self.__hass_api.stop()

    async def __all_events_callback(
        self,
        event_type: str,
        event_data: dict[str, Any],
    ) -> None:
        # Registry-update events invalidate the affected registry snapshot.
        # Refresh it out-of-band so a slow re-fetch never blocks
        # the 5s per-event callback budget in the api receiver, and so a refresh
        # failure can't tear down event processing for everything else.
        if event_type in _REGISTRY_EVENT_TO_NAME:
            self.__request_registry_refresh(_REGISTRY_EVENT_TO_NAME[event_type])

        # The HA core config changed (location, units, timezone, ...). Refresh
        # the cached snapshot out-of-band, same as registries.
        if event_type == "core_config_updated":
            run_and_forget_task(
                self.__refresh_ha_core_config(),
                name="hass_refresh_core_config",
            )

        if event_type == "homeassistant_started" and self.__reload_reason == "hass_restart":
            _logcore.warning(
                "Received Homeassistant started event. Starting any stopped app that use Hass API",
            )
            run_and_forget_task(self.__start_apps_on_hass_started(), name="hass_start_apps_on_ha_started")

        if event_type == "homeassistant_stop" and self.__reload_reason is None:
            _logcore.warning(
                "Received Homeassistant Stop event. Stopping all apps that use Hass API",
            )
            self.__reload_reason = "hass_restart"
            # Terminating every app can easily exceed the 5s per-event callback
            # timeout in the api receiver, which would cancel the teardown
            # mid-flight and leave apps half-finalized. Detach it so
            # this callback returns promptly and app finalization runs to
            # completion outside that budget.
            run_and_forget_task(
                self.__stop_dependent_apps(),
                name="hass_stop_apps_on_ha_stop",
            )

        if event_type == "state_changed":
            try:
                await self.__process_state_changed(event_data)
                await self.__event_publisher.publish_event(
                    f"{event_type}={event_data['entity_id']}",
                    event_data,
                )

            except Exception as e:
                _logcore.exception(
                    "Error when processing {event_data}",
                    e,
                    event_data=event_data,
                )
        await self.__event_publisher.publish_event(event_type, event_data)

    async def __process_state_changed(self, event_data: dict[str, HassData]) -> None:
        entity_id = get_type_instance_for_entity_id(str(event_data["entity_id"]))

        if event_data.get("new_state") is None:
            _logcore.trace(
                "No New State received for `state_changed` event for {entity_id}, event_data {event_data}",
                entity_id=entity_id,
                event_data=event_data,
            )
            self.__pop_entity_state_cache(entity_id)
            return

        new_entity_data = EntityState.from_dict(event_data["new_state"])

        if entity_id not in self.__entity_state_cache:
            self.__update_entity_state_cache(entity_id, new_entity_data)
            return

        if self.__entity_state_cache[entity_id].last_updated > new_entity_data.last_updated:
            _logcore.critical(
                "Tried to replace a newer state on entity_cache with an older state. "
                f"Original State Date: {self.__entity_state_cache[entity_id].last_updated.isoformat()} "
                f"Updated State Date: {new_entity_data.last_updated.isoformat()} "
                f"Original State: {self.__entity_state_cache[entity_id]}. "
                f"Updated State: {new_entity_data}",
            )
            return

        if self.__entity_state_cache[entity_id].last_updated == new_entity_data.last_updated:
            return

        self.__update_entity_state_cache(entity_id, new_entity_data)

    def __update_entity_state_cache(self, entity_id: EntityID, entity_data: EntityState) -> None:
        if isinstance(entity_id, str):
            _logcore.warning("Tried to register a string as an EntityID: '{entity_id}'", entity_id=entity_id)
            entity_id = get_type_instance_for_entity_id(entity_id)

        self.__entity_state_cache[entity_id] = entity_data

    def __pop_entity_state_cache(self, entity_id: EntityID) -> None:
        # Default to None so removing an entity absent from the cache (possible
        # after a missed event) doesn't raise KeyError and suppress the
        # per-entity `state_changed` removal publication.
        self.__entity_state_cache.pop(entity_id, None)

    def get_state(self, entity_id: EntityID) -> EntityState | None:
        return self.__entity_state_cache.get(entity_id, None)

    def entity_exists_in_cache(self, entity_id: EntityID) -> bool:
        return entity_id in self.__entity_state_cache

    def get_entity_id_by_attribute(self, attribute: str, value: PrimitiveHassValue | None) -> list[EntityID]:
        return [
            x.entity_id
            for x in self.__entity_state_cache.values()
            if attribute in x.attributes and (value is None or x.attributes[attribute] == value)  # type: ignore
        ]

    def get_all_entities(self) -> list[EntityState]:
        return list(self.__entity_state_cache.values())

    def get_all_entity_ids(self) -> frozenset[EntityID]:
        return frozenset(self.__entity_state_cache.keys())

    def is_connected(self) -> bool:
        """Return True if the Home Assistant WebSocket is currently connected.

        This reflects the live connection (set when the event subscription goes
        live, cleared on disconnect/stop), NOT merely whether the engine has been
        started — so consumers correctly see ``False`` during an outage/reconnect.
        """
        return self.__is_connected

    async def fire_event(
        self,
        event_type: str,
        event_data: HassData | None = None,
    ) -> None:
        # dry-run guard — log and skip the write.
        # Safely fall back to False when config is unavailable (test isolation).
        try:
            _dry_run = get_main_config().dry_run
        except Exception:  # pylint: disable=broad-except
            _dry_run = False
        if _dry_run:
            _logcore.info(
                "DRY-RUN: would fire_event({event_type}, data={event_data})",
                event_type=event_type,
                event_data=event_data,
            )
            return
        await self.__hass_api.fire_event(event_type, event_data)

    async def unsubscribe_trigger(self, subscription_id: int) -> bool:
        return await self.__hass_api.unsubscribe_events(subscription_id)

    async def subscribe_trigger(
        self,
        callback: Callable[[int, HassData], Awaitable[None]],
        trigger: HassData,
    ) -> int:
        return await self.__hass_api.subscribe_trigger(callback, trigger)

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
        # dry-run guard — log and skip the write, returning None.
        # Safely fall back to False when config is unavailable (test isolation).
        try:
            _dry_run = get_main_config().dry_run
        except Exception:  # pylint: disable=broad-except
            _dry_run = False
        if _dry_run:
            _logcore.info(
                "DRY-RUN: would call_service({domain}.{service}, "
                "entity_id={entity_id}, area_id={area_id}, floor_id={floor_id}, "
                "device_id={device_id}, label_id={label_id}, data={service_data})",
                domain=domain,
                service=service,
                entity_id=entity_id,
                area_id=area_id,
                floor_id=floor_id,
                device_id=device_id,
                label_id=label_id,
                service_data=service_data,
            )
            return None
        return await self.__hass_api.call_service(
            domain=domain,
            service=service,
            service_data=service_data,
            entity_id=entity_id,
            area_id=area_id,
            floor_id=floor_id,
            device_id=device_id,
            label_id=label_id,
            return_response=return_response,
        )

    async def get_service_definitions(self, *, reset: bool = False) -> HassData:
        # Cache the full catalog once at the HassCore level so every app doesn't
        # issue its own `get_services` round-trip. The cache is
        # invalidated on reconnect (see __handle_connected) and can be forced
        # with reset=True.
        if not reset and self.__cached_service_definitions is not None:
            return self.__cached_service_definitions

        async with self.__service_definitions_lock:
            if reset:
                self.__cached_service_definitions = None

            if self.__cached_service_definitions is None:
                self.__cached_service_definitions = await self.__hass_api.get_services()

            return self.__cached_service_definitions

    # --- Registry cache ---

    async def __refresh_all_registries(self) -> None:
        """Re-fetch every registry snapshot. Called on (re)connect.

        Each registry is refreshed independently so one failing fetch doesn't
        prevent the others from priming.
        """
        for registry_name in _REGISTRY_NAMES:
            await self.__refresh_registry(registry_name)

    def __request_registry_refresh(self, registry_name: str) -> None:
        """Coalesce registry-update events into at most one fetch in flight.

        HA fires one ``*_registry_updated`` event per changed entry, hundreds
        during its startup. Fetching the full registry for each one ran
        hundreds of multi-megabyte downloads at once; decoding them stalled the
        loop until HA dropped the connection ("Client unable to keep up with
        pending messages"). One fetch after the burst sees every change.
        """
        self.__registry_refresh_dirty.add(registry_name)
        if registry_name in self.__registry_refresh_running:
            return
        self.__registry_refresh_running.add(registry_name)
        run_and_forget_task(
            self.__coalesced_registry_refresh(registry_name),
            name=f"hass_refresh_{registry_name}_registry",
        )

    async def __coalesced_registry_refresh(self, registry_name: str) -> None:
        try:
            while registry_name in self.__registry_refresh_dirty:
                self.__registry_refresh_dirty.discard(registry_name)
                await self.__refresh_registry(registry_name)
        finally:
            self.__registry_refresh_running.discard(registry_name)

    async def __refresh_registry(self, registry_name: str) -> None:
        """Re-fetch a single registry snapshot, keeping the old one on failure.

        A refresh failure (connection dropped, command error) must not corrupt
        the existing snapshot — apps keep reading the last good data until the
        next successful refresh (spec: "Handle cache refresh failures without
        corrupting existing registry data").
        """
        command = _REGISTRY_LIST_COMMANDS[registry_name]
        try:
            entries = await self.__hass_api.list_registry(command)
        except (HassApiConnectionError, HassApiCommandError) as e:
            _logcore.warning(
                "Failed to refresh `{registry}` registry via `{command}`; keeping previous snapshot. {error}",
                registry=registry_name,
                command=command,
                error=e,
            )
            return

        self.__store_registry_snapshot(registry_name, entries)

    def __store_registry_snapshot(self, registry_name: str, entries: list[HassData]) -> None:
        if registry_name == "area":
            self.__registry_areas = {area.id: area for e in entries if (area := Area.from_dict(e))}  # type: ignore[arg-type]
        elif registry_name == "floor":
            self.__registry_floors = {floor.id: floor for e in entries if (floor := Floor.from_dict(e))}  # type: ignore[arg-type]
        elif registry_name == "label":
            self.__registry_labels = {label.id: label for e in entries if (label := Label.from_dict(e))}  # type: ignore[arg-type]
        elif registry_name == "device":
            self.__registry_devices = {dev.id: dev for e in entries if (dev := Device.from_dict(e))}  # type: ignore[arg-type]
        elif registry_name == "entity":
            self.__registry_entities = {
                entry.entity_id: entry
                for e in entries
                if (entry := EntityRegistryEntry.from_dict(e))  # type: ignore[arg-type]
            }
        _logcore.debug(
            "Refreshed `{registry}` registry snapshot ({count} entries)",
            registry=registry_name,
            count=len(entries),
        )

    def get_registry_areas(self) -> dict[str, Area]:
        return self.__registry_areas or {}

    def get_registry_floors(self) -> dict[str, Floor]:
        return self.__registry_floors or {}

    def get_registry_labels(self) -> dict[str, Label]:
        return self.__registry_labels or {}

    def get_registry_devices(self) -> dict[str, Device]:
        return self.__registry_devices or {}

    def get_registry_entities(self) -> dict[EntityID, EntityRegistryEntry]:
        return self.__registry_entities or {}

    async def refresh_registry(self, registry_name: str) -> None:
        """Force a re-fetch of a single registry (used by tests and manual refresh)."""
        if registry_name not in _REGISTRY_LIST_COMMANDS:
            msg = f"Unknown registry: {registry_name!r}"
            raise ValueError(msg)
        await self.__refresh_registry(registry_name)

    async def __refresh_ha_core_config(self) -> None:
        """Re-fetch the HA core config, keeping the old snapshot on failure.

        A refresh failure (connection dropped, command error) must not corrupt
        the existing config — apps keep reading the last good data until the
        next successful refresh, mirroring the registry refresh contract.
        """
        try:
            config_data = await self.__hass_api.get_config()
        except (HassApiConnectionError, HassApiCommandError) as e:
            _logcore.warning(
                "Failed to refresh HA core config via `get_config`; keeping previous snapshot. {error}",
                error=e,
            )
            return

        self.__ha_core_config = HaCoreConfig.from_dict(config_data)
        _logcore.debug(
            "Refreshed HA core config (version={version}, tz={tz}, unit_system={units})",
            version=self.__ha_core_config.version,
            tz=self.__ha_core_config.time_zone,
            units=self.__ha_core_config.unit_system,
        )

    def get_ha_core_config(self) -> HaCoreConfig:
        """Get the cached Home Assistant core configuration.

        Returns a conservative default config (0/0 location, metric, UTC,
        version "unknown") when the config has never been fetched.
        """
        return self.__ha_core_config or HaCoreConfig(
            latitude=0.0,
            longitude=0.0,
            elevation=0,
            unit_system="metric",
            time_zone="UTC",
            version="unknown",
        )

    async def search_related(
        self,
        item_type: str,
        item_id: str,
    ) -> HassData:
        return await self.__hass_api.search_related(item_type, item_id)

    async def render_template(
        self,
        template: str,
        variables: HassData | None = None,
    ) -> HassData:
        """One-shot template render.

        Args:
            template: The Jinja2 template string to render.
            variables: Optional variables dict to pass to the template.

        Returns:
            The rendered result value.

        """
        return await self.__hass_api.render_template(template, variables)

    async def subscribe_render_template(
        self,
        callback: Callable[[int, HassData], Awaitable[None]],
        template: str,
        variables: HassData | None = None,
    ) -> int:
        """Subscribe to template re-renders.

        Args:
            callback: Async function to call on each template re-render event.
            template: The Jinja2 template string to render.
            variables: Optional variables dict to pass to the template.

        Returns:
            Subscription ID.

        """
        return await self.__hass_api.subscribe_render_template(callback, template, variables)

    async def unsubscribe_render_template(self, subscription_id: int) -> bool:
        """Unsubscribe from a render_template subscription.

        Args:
            subscription_id: The subscription ID to cancel.

        Returns:
            True if unsubscription was successful.

        """
        return await self.__hass_api.unsubscribe_render_template(subscription_id)

    async def send_raw_command(self, command_type: str, command_args: HassData) -> HassData | list[HassData]:
        return await self.__hass_api.send_command(command_type, command_args)

    async def get_history(
        self,
        entity_ids: list[EntityID],
        start: datetime.datetime,
        end: datetime.datetime | None,
        *,
        minimal: bool,
        significant_changes_only: bool,
    ) -> dict[str, list[dict[str, Any]]]:
        """Send ``history/history_during_period`` and return raw per-entity lists."""
        cmd: HassData = {
            "start_time": start.isoformat(),
            "entity_ids": [str(eid) for eid in entity_ids],
            "minimal_response": minimal,
            "significant_changes_only": significant_changes_only,
            "no_attributes": minimal,
        }
        if end is not None:
            cmd["end_time"] = end.isoformat()
        result = await self.__hass_api.send_command("history/history_during_period", cmd)
        # HA returns a dict mapping entity_id -> list of state dicts.
        # The `send_command` helper returns `response["result"]` which for this
        # command is the dict directly.
        if isinstance(result, dict):
            return result  # type: ignore[return-value]
        return {}

    async def get_statistics(
        self,
        statistic_ids: list[str],
        period: str,
        start: datetime.datetime,
        end: datetime.datetime | None,
        units: dict[str, str] | None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Send ``recorder/statistics_during_period`` and return raw per-id lists."""
        cmd: HassData = {
            "start_time": start.isoformat(),
            "period": period,
            "statistic_ids": statistic_ids,  # type: ignore[dict-item]
        }
        if end is not None:
            cmd["end_time"] = end.isoformat()
        if units is not None:
            cmd["units"] = units  # type: ignore[assignment]
        result = await self.__hass_api.send_command("recorder/statistics_during_period", cmd)
        if isinstance(result, dict):
            return result  # type: ignore[return-value]
        return {}

    async def get_statistics_metadata(
        self,
        statistic_ids: list[str] | None,
    ) -> list[dict[str, Any]]:
        """Send ``recorder/get_statistics_metadata`` and return raw metadata list."""
        cmd: HassData = {}
        if statistic_ids is not None:
            cmd["statistic_ids"] = statistic_ids  # type: ignore[assignment]
        result = await self.__hass_api.send_command("recorder/get_statistics_metadata", cmd)
        if isinstance(result, list):
            return result  # type: ignore[return-value]
        return []
