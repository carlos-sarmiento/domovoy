from __future__ import annotations

# pyright: reportArgumentType=false, reportCallIssue=false, reportReturnType=false
import datetime
import re
from collections.abc import Awaitable, Callable

from domovoy.core.services.event_listener import EventListener
from domovoy.plugins.hass.core import EntityState
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
from domovoy.plugins.hass.registry import Area, Device, EntityRegistryEntry, Floor, Label
from domovoy.plugins.hass.types import EntityID, HassData, PrimitiveHassValue

from .clock import FakeClock
from .service_calls import ServiceCalls

# The ServEnts custom component sets every entity's registry unique_id to
# "sensor-<servent_id>" regardless of platform (frozen contract, see the
# component's ``servent_unique_id``). The fake mirrors this so orphan detection
# and per-entity removal exercise the same prefix-stripping path as production.
_SERVENT_REGISTRY_UNIQUE_ID_PREFIX = "sensor-"


def _normalize_entity_id(entity_id: EntityID | str) -> EntityID:
    if isinstance(entity_id, EntityID):
        return entity_id
    return get_type_instance_for_entity_id(str(entity_id))


def _slugify(value: object) -> str:
    text = str(value).strip().lower()
    text = re.sub(r"[^a-z0-9_]+", "_", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text or "entity"


def _to_wire_state(entity_type: str, state: object) -> object:
    if entity_type in {"switch", "binary_sensor"} and isinstance(state, bool):
        return "on" if state else "off"
    return state


class FakeHassCore:
    """In-memory Home Assistant core for app-harness tests."""

    def __init__(
        self,
        event_listener: EventListener,
        clock: FakeClock,
        service_calls: ServiceCalls,
    ) -> None:
        self._event_listener = event_listener
        self._clock = clock
        self.service_calls = service_calls
        self.fired_events: list[tuple[str, HassData]] = []
        self.trigger_subscriptions: dict[int, tuple[Callable[[int, HassData], Awaitable[None]], HassData]] = {}
        self.template_subscriptions: dict[
            int,
            tuple[Callable[[int, object], Awaitable[None]], str, HassData | None],
        ] = {}
        self.raw_commands: list[tuple[str, HassData]] = []
        self.history: dict[str, list[HassData]] = {}
        self.statistics: dict[str, list[HassData]] = {}
        self.statistics_metadata: list[HassData] = []
        self.service_definitions: HassData = {}
        self.rendered_templates: dict[str, object] = {}
        self.service_responses: dict[str, HassData | None] = {}
        self._states: dict[EntityID, EntityState] = {}
        self._registry_entities: dict[EntityID, EntityRegistryEntry] = {}
        self._timestamp_counter = 0
        self._subscription_counter = 0

    def _next_timestamp(self) -> datetime.datetime:
        self._timestamp_counter += 1
        return self._clock.now + datetime.timedelta(microseconds=self._timestamp_counter)

    def _state_dict(
        self,
        entity_id: EntityID,
        state: PrimitiveHassValue,
        attributes: HassData | None,
        *,
        last_changed: datetime.datetime,
        last_updated: datetime.datetime,
    ) -> HassData:
        return {
            "entity_id": str(entity_id),
            "state": state,
            "last_changed": last_changed,
            "last_updated": last_updated,
            "attributes": dict(attributes or {}),
            "context": {},
        }

    def set_state(
        self,
        entity_id: EntityID | str,
        state: PrimitiveHassValue,
        attributes: HassData | None = None,
    ) -> EntityState:
        typed_id = _normalize_entity_id(entity_id)
        previous = self._states.get(typed_id)
        timestamp = self._next_timestamp()
        last_changed = previous.last_changed if previous is not None and previous.state == state else timestamp
        raw = self._state_dict(
            typed_id,
            state,
            attributes if attributes is not None else (previous.attributes if previous else {}),
            last_changed=last_changed,
            last_updated=timestamp,
        )
        entity_state = EntityState.from_dict(raw)
        self._states[typed_id] = entity_state
        return entity_state

    async def inject_state(
        self,
        entity_id: EntityID | str,
        state: PrimitiveHassValue,
        attributes: HassData | None = None,
    ) -> EntityState:
        typed_id = _normalize_entity_id(entity_id)
        old_state = self._states.get(typed_id)
        new_state = self.set_state(typed_id, state, attributes)
        await self._publish_state_changed(typed_id, old_state, new_state)
        return new_state

    async def _publish_state_changed(
        self,
        entity_id: EntityID,
        old_state: EntityState | None,
        new_state: EntityState | None,
    ) -> None:
        event_data = {
            "entity_id": str(entity_id),
            "old_state": old_state.to_dict() if old_state is not None else None,
            "new_state": new_state.to_dict() if new_state is not None else None,
        }
        await self._event_listener.publish_event(f"state_changed={entity_id}", event_data)
        await self._event_listener.publish_event("state_changed", event_data)

    def get_state(self, entity_id: EntityID) -> EntityState | None:
        return self._states.get(_normalize_entity_id(entity_id))

    def entity_exists_in_cache(self, entity_id: EntityID) -> bool:
        return _normalize_entity_id(entity_id) in self._states

    def get_entity_id_by_attribute(self, attribute: str, value: PrimitiveHassValue | None) -> list[EntityID]:
        return [
            state.entity_id
            for state in self._states.values()
            if attribute in state.attributes and (value is None or state.attributes[attribute] == value)
        ]

    def get_registry_areas(self) -> dict[str, Area]:
        return {}

    def get_registry_floors(self) -> dict[str, Floor]:
        return {}

    def get_registry_labels(self) -> dict[str, Label]:
        return {}

    def get_registry_devices(self) -> dict[str, Device]:
        return {}

    def get_registry_entities(self) -> dict[EntityID, EntityRegistryEntry]:
        return self._registry_entities

    def get_all_entities(self) -> list[EntityState]:
        return list(self._states.values())

    def get_all_entity_ids(self) -> frozenset[EntityID]:
        return frozenset(self._states.keys())

    def is_connected(self) -> bool:
        return True

    async def fire_event(self, event_type: str, event_data: HassData | None = None) -> None:
        payload = dict(event_data or {})
        self.fired_events.append((event_type, payload))
        await self._event_listener.publish_event(event_type, payload)

    async def subscribe_trigger(
        self,
        callback: Callable[[int, HassData], Awaitable[None]],
        trigger: HassData,
    ) -> int:
        self._subscription_counter += 1
        subscription_id = self._subscription_counter
        self.trigger_subscriptions[subscription_id] = (callback, trigger)
        return subscription_id

    async def unsubscribe_trigger(self, subscription_id: int) -> bool:
        return self.trigger_subscriptions.pop(subscription_id, None) is not None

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
        data = dict(service_data or {})
        if entity_id is not None:
            data["entity_id"] = entity_id
        if area_id is not None:
            data["area_id"] = area_id
        if floor_id is not None:
            data["floor_id"] = floor_id
        if device_id is not None:
            data["device_id"] = device_id
        if label_id is not None:
            data["label_id"] = label_id

        self.service_calls.record(domain, service, **data)

        if domain == "servents" and service == "create_entity":
            self._create_servent_entity(data)
        elif domain == "servents" and service == "update_state":
            await self._update_servent_entity(data)
        elif domain == "servents" and service == "remove_entity":
            await self._remove_servent_entity(data)
        elif domain == "servents" and service == "trigger_event":
            event_type = str(data.get("event_type") or data.get("event") or "servent_event")
            await self.fire_event(event_type, data)

        if return_response:
            return self.service_responses.get(f"{domain}.{service}", {})
        return self.service_responses.get(f"{domain}.{service}")

    def _create_servent_entity(self, data: HassData) -> EntityState:
        entities = data.get("entities")
        if isinstance(entities, list):
            created: EntityState | None = None
            for raw_entity in entities:
                if isinstance(raw_entity, dict):
                    created = self._create_servent_entity(raw_entity)
            if created is not None:
                return created
            return self.set_state("sensor.servent", "unknown", {"servent_id": "servent"})

        entity_type = str(
            data.get("entity_type") or data.get("platform") or data.get("domain") or data.get("type") or "sensor",
        )
        servent_id = str(
            data.get("servent_id") or data.get("unique_id") or data.get("object_id") or data.get("name") or "servent",
        )
        object_id = _slugify(data.get("object_id") or servent_id)
        entity_id = _normalize_entity_id(f"{entity_type}.{object_id}")
        attributes = dict(data.get("attributes") or {})
        attributes["servent_id"] = servent_id
        for key in ("friendly_name", "name", "device_class", "unit_of_measurement", "state_class", "options"):
            if key in data and key not in attributes:
                attributes[key] = data[key]
        state = data.get("state", data.get("default_state", data.get("initial_state", "unknown")))
        state = _to_wire_state(entity_type, state)
        entity_state = self.set_state(entity_id, state, attributes)

        # Mirror the ServEnts component's entity-registry entry so
        # self.hass.registry sees the entity with its frozen "sensor-<servent_id>"
        # unique_id and platform="servents".
        self._registry_entities[entity_id] = EntityRegistryEntry(
            entity_id=entity_id,
            platform="servents",
            unique_id=f"{_SERVENT_REGISTRY_UNIQUE_ID_PREFIX}{servent_id}",
            name=str(attributes.get("friendly_name") or data.get("name") or servent_id),
        )
        return entity_state

    async def _update_servent_entity(self, data: HassData) -> None:
        entity_id = data.get("entity_id")
        if entity_id is None:
            servent_id = data.get("servent_id")
            matches = self.get_entity_id_by_attribute("servent_id", servent_id) if servent_id is not None else []
            entity_id = matches[0] if matches else None
        if entity_id is None:
            return

        typed_id = _normalize_entity_id(entity_id)
        previous = self._states.get(typed_id)
        state = data.get("state", data.get("value", data.get("native_value", data.get("new_state", "unknown"))))
        entity_type = str(typed_id).split(".", 1)[0]
        state = _to_wire_state(entity_type, state)
        attributes = dict(previous.attributes if previous is not None else {})
        attributes.update(dict(data.get("attributes") or {}))
        new_state = self.set_state(typed_id, state, attributes)
        await self._publish_state_changed(typed_id, previous, new_state)

    async def _remove_servent_entity(self, data: HassData) -> None:
        servent_id = data.get("servent_id")
        if servent_id is None:
            return

        matches = self.get_entity_id_by_attribute("servent_id", servent_id)
        for entity_id in matches:
            typed_id = _normalize_entity_id(entity_id)
            self._registry_entities.pop(typed_id, None)
            previous = self._states.pop(typed_id, None)
            if previous is not None:
                await self._publish_state_changed(typed_id, previous, None)

    async def render_template(self, template: str, variables: HassData | None = None) -> object:
        del variables
        return self.rendered_templates.get(template, "")

    async def subscribe_render_template(
        self,
        callback: Callable[[int, object], Awaitable[None]],
        template: str,
        variables: HassData | None = None,
    ) -> int:
        self._subscription_counter += 1
        subscription_id = self._subscription_counter
        self.template_subscriptions[subscription_id] = (callback, template, variables)
        return subscription_id

    async def send_raw_command(self, command_type: str, command_args: HassData) -> HassData | list[HassData]:
        self.raw_commands.append((command_type, dict(command_args)))
        return {}

    async def get_service_definitions(self, *, reset: bool = False) -> HassData:
        del reset
        return dict(self.service_definitions)

    async def get_history(
        self,
        *,
        entity_ids: EntityID | list[EntityID],
        start: datetime.datetime,
        end: datetime.datetime | None = None,
        minimal: bool = True,
        significant_changes_only: bool = False,
    ) -> dict[str, list[HassData]]:
        del start, end, minimal, significant_changes_only
        ids = entity_ids if isinstance(entity_ids, list) else [entity_ids]
        return {str(entity_id): list(self.history.get(str(entity_id), [])) for entity_id in ids}

    async def get_statistics(
        self,
        *,
        statistic_ids: str | list[str],
        period: str,
        start: datetime.datetime,
        end: datetime.datetime | None = None,
        units: dict[str, str] | None = None,
    ) -> dict[str, list[HassData]]:
        del period, start, end, units
        ids = statistic_ids if isinstance(statistic_ids, list) else [statistic_ids]
        return {stat_id: list(self.statistics.get(stat_id, [])) for stat_id in ids}

    async def get_statistics_metadata(self, *, statistic_ids: str | list[str] | None = None) -> list[HassData]:
        if statistic_ids is None:
            return list(self.statistics_metadata)
        ids = set(statistic_ids if isinstance(statistic_ids, list) else [statistic_ids])
        return [row for row in self.statistics_metadata if row.get("statistic_id") in ids]
