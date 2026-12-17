"""Home Assistant registry access — areas, floors, labels, devices, entities.

Home Assistant lets a homeowner organize their instance into areas, floors, and
labels, and links entities to physical devices. That structure lives in HA's
*registries*, which are separate from the entity state cache: the state cache
carries live attributes (friendly_name, device_class, ...) but not registry
metadata (area assignment, labels, device linkage, disabled/hidden flags,
unique_id).

This module exposes typed snapshots of those registries plus expansion helpers
(``entities(area=..., domain=...)``, ``devices(label=...)``, ...) so apps can
say "every light in the basement" or "everything labelled critical" without
hardcoding entity lists.

The snapshots are cached in :class:`~domovoy.plugins.hass.core.HassCore` beside
the state cache, primed on connect, refreshed on the ``*_registry_updated``
events HA already delivers over the firehose subscription, and re-fetched after
a reconnect. This module only contains the typed data model and the read-side
:class:`RegistryHelper`; the caching lives in ``HassCore``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
from domovoy.plugins.hass.types import EntityID

if TYPE_CHECKING:
    from domovoy.plugins.hass.core import HassCore


def _as_str_list(value: Any) -> list[str]:  # noqa: ANN401
    """Coerce a HA registry list field (labels, aliases) to ``list[str]``.

    HA serializes sets to lists, but a missing key yields ``None``. Normalize
    both to an empty list so callers never have to guard.
    """
    if not value:
        return []
    return [str(item) for item in value]


@dataclass(frozen=True)
class Area:
    """A Home Assistant area (a room or logical grouping of devices/entities)."""

    id: str
    name: str
    floor_id: str | None = None
    labels: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    icon: str | None = None
    picture: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Area:
        return cls(
            id=data["area_id"],
            name=data.get("name") or "",
            floor_id=data.get("floor_id"),
            labels=_as_str_list(data.get("labels")),
            aliases=_as_str_list(data.get("aliases")),
            icon=data.get("icon"),
            picture=data.get("picture"),
            raw=data,
        )


@dataclass(frozen=True)
class Floor:
    """A Home Assistant floor (a level grouping of areas)."""

    id: str
    name: str
    level: int | None = None
    icon: str | None = None
    aliases: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Floor:
        return cls(
            id=data["floor_id"],
            name=data.get("name") or "",
            level=data.get("level"),
            icon=data.get("icon"),
            aliases=_as_str_list(data.get("aliases")),
            raw=data,
        )


@dataclass(frozen=True)
class Label:
    """A Home Assistant label (a cross-cutting tag applied to areas/devices/entities)."""

    id: str
    name: str
    color: str | None = None
    icon: str | None = None
    description: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Label:
        return cls(
            id=data["label_id"],
            name=data.get("name") or "",
            color=data.get("color"),
            icon=data.get("icon"),
            description=data.get("description"),
            raw=data,
        )


@dataclass(frozen=True)
class Device:
    """A Home Assistant device (a physical device grouping one or more entities)."""

    id: str
    name: str | None = None
    name_by_user: str | None = None
    area_id: str | None = None
    labels: list[str] = field(default_factory=list)
    manufacturer: str | None = None
    model: str | None = None
    model_id: str | None = None
    sw_version: str | None = None
    hw_version: str | None = None
    serial_number: str | None = None
    entry_type: str | None = None
    disabled_by: str | None = None
    via_device_id: str | None = None
    config_entries: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def display_name(self) -> str | None:
        """The user-assigned name if present, otherwise the integration name."""
        return self.name_by_user or self.name

    @property
    def is_disabled(self) -> bool:
        return self.disabled_by is not None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Device:
        return cls(
            id=data["id"],
            name=data.get("name"),
            name_by_user=data.get("name_by_user"),
            area_id=data.get("area_id"),
            labels=_as_str_list(data.get("labels")),
            manufacturer=data.get("manufacturer"),
            model=data.get("model"),
            model_id=data.get("model_id"),
            sw_version=data.get("sw_version"),
            hw_version=data.get("hw_version"),
            serial_number=data.get("serial_number"),
            entry_type=data.get("entry_type"),
            disabled_by=data.get("disabled_by"),
            via_device_id=data.get("via_device_id"),
            config_entries=_as_str_list(data.get("config_entries")),
            raw=data,
        )


@dataclass(frozen=True)
class EntityRegistryEntry:
    """A Home Assistant entity registry entry — the registry metadata for an entity.

    This is distinct from the live :class:`~domovoy.plugins.hass.core.EntityState`:
    the registry entry carries the entity's *organizational* metadata (area,
    device linkage, labels, hidden/disabled flags, unique_id), not its current
    value.
    """

    entity_id: EntityID
    id: str | None = None
    name: str | None = None
    original_name: str | None = None
    platform: str | None = None
    area_id: str | None = None
    device_id: str | None = None
    labels: list[str] = field(default_factory=list)
    unique_id: str | None = None
    entity_category: str | None = None
    hidden_by: str | None = None
    disabled_by: str | None = None
    icon: str | None = None
    translation_key: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def display_name(self) -> str | None:
        """The user-assigned name if present, otherwise the original name."""
        return self.name or self.original_name

    @property
    def is_hidden(self) -> bool:
        return self.hidden_by is not None

    @property
    def is_disabled(self) -> bool:
        return self.disabled_by is not None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EntityRegistryEntry:
        return cls(
            entity_id=get_type_instance_for_entity_id(data["entity_id"]),
            id=data.get("id"),
            name=data.get("name"),
            original_name=data.get("original_name"),
            platform=data.get("platform"),
            area_id=data.get("area_id"),
            device_id=data.get("device_id"),
            labels=_as_str_list(data.get("labels")),
            unique_id=data.get("unique_id"),
            entity_category=data.get("entity_category"),
            hidden_by=data.get("hidden_by"),
            disabled_by=data.get("disabled_by"),
            icon=data.get("icon"),
            translation_key=data.get("translation_key"),
            raw=data,
        )


class RegistryHelper:
    """Read-side accessor for the cached Home Assistant registries.

    Exposed as ``self.hass.registry``. All methods read from the snapshot cached
    in :class:`~domovoy.plugins.hass.core.HassCore`; none hit the network. The
    cache is primed on connect and refreshed by registry-update events, so
    results reflect HA within one event round-trip of any change.

    Every method raises :class:`DomovoyHassNotEnabledError` when Home Assistant
    is not configured.

    Area/floor/label lookups accept either the registry id or a case-insensitive
    name/alias, so apps can say ``area="Basement"`` without knowing the id.
    """

    def __init__(self, hass_core: HassCore | None) -> None:
        self.__hass_core = hass_core

    def _require_hass(self) -> HassCore:
        if self.__hass_core is None:
            raise DomovoyHassNotEnabledError
        return self.__hass_core

    # --- Whole-registry listings ---

    def areas(self) -> list[Area]:
        """All areas known to Home Assistant."""
        return list(self._require_hass().get_registry_areas().values())

    def floors(self) -> list[Floor]:
        """All floors known to Home Assistant."""
        return list(self._require_hass().get_registry_floors().values())

    def labels(self) -> list[Label]:
        """All labels known to Home Assistant."""
        return list(self._require_hass().get_registry_labels().values())

    def all_devices(self) -> list[Device]:
        """All devices in the device registry."""
        return list(self._require_hass().get_registry_devices().values())

    def all_entities(self) -> list[EntityRegistryEntry]:
        """All entries in the entity registry."""
        return list(self._require_hass().get_registry_entities().values())

    # --- Single-item lookups ---

    def area(self, name_or_id: str) -> Area | None:
        """Resolve an area by id, name, or alias (name/alias case-insensitive)."""
        return self.__resolve_area(name_or_id)

    def floor(self, name_or_id: str) -> Floor | None:
        """Resolve a floor by id, name, or alias (name/alias case-insensitive)."""
        return self.__resolve_floor(name_or_id)

    def label(self, name_or_id: str) -> Label | None:
        """Resolve a label by id or name (name case-insensitive)."""
        return self.__resolve_label(name_or_id)

    def device(self, device_id: str) -> Device | None:
        """Look up a single device by its device registry id."""
        return self._require_hass().get_registry_devices().get(device_id)

    def entity(self, entity_id: EntityID | str) -> EntityRegistryEntry | None:
        """Look up a single entity registry entry by entity id."""
        eid = get_type_instance_for_entity_id(entity_id) if isinstance(entity_id, str) else entity_id
        return self._require_hass().get_registry_entities().get(eid)

    # --- Expansion helpers ---

    def devices(
        self,
        *,
        area: str | None = None,
        floor: str | None = None,
        label: str | None = None,
    ) -> list[Device]:
        """List devices, optionally filtered by area, floor, and/or label.

        ``area``/``floor``/``label`` may be a registry id or a name/alias.
        Filters combine with AND. A filter that resolves to nothing yields an
        empty result (rather than raising).
        """
        area_ids = self.__area_ids_for_filters(area=area, floor=floor)
        label_id = self.__label_id_or_none(label)

        result: list[Device] = []
        for dev in self._require_hass().get_registry_devices().values():
            if area_ids is not None and dev.area_id not in area_ids:
                continue
            if label_id is not None and label_id not in dev.labels:
                continue
            result.append(dev)
        return result

    def entities(
        self,
        *,
        area: str | None = None,
        floor: str | None = None,
        label: str | None = None,
        device: str | None = None,
        domain: str | None = None,
    ) -> list[EntityID]:
        """Expand a set of filters into concrete typed EntityIDs.

        This is the killer helper: ``entities(area="basement", domain="light")``
        returns every light EntityID in the basement without the app ever
        touching HA's registry structure.

        Area/label filters consider an entity to *belong to* an area/label
        either directly (its own registry ``area_id``/``labels``) or via its
        device (the device's ``area_id``/``labels``), matching HA's own
        inheritance rules. ``floor`` expands to the set of areas on that floor.
        Filters combine with AND. A filter that resolves to nothing yields an
        empty result.
        """
        hass = self._require_hass()
        devices_by_id = hass.get_registry_devices()

        area_ids = self.__area_ids_for_filters(area=area, floor=floor)
        label_id = self.__label_id_or_none(label)
        device_id = self.__resolve_device_id(device)

        result: list[EntityID] = []
        for entry in hass.get_registry_entities().values():
            entry_device = devices_by_id.get(entry.device_id) if entry.device_id else None

            if domain is not None and entry.entity_id.get_domain() != domain:
                continue

            if device_id is not None and entry.device_id != device_id:
                continue

            if area_ids is not None:
                effective_area = entry.area_id or (entry_device.area_id if entry_device else None)
                if effective_area not in area_ids:
                    continue

            if label_id is not None:
                entity_labels = set(entry.labels)
                if entry_device is not None:
                    entity_labels |= set(entry_device.labels)
                if label_id not in entity_labels:
                    continue

            result.append(entry.entity_id)

        return result

    def areas_on_floor(self, floor: str) -> list[Area]:
        """All areas assigned to the given floor (id, name, or alias)."""
        resolved = self.__resolve_floor(floor)
        if resolved is None:
            return []
        return [area for area in self._require_hass().get_registry_areas().values() if area.floor_id == resolved.id]

    def entities_in_area(self, area: str, *, domain: str | None = None) -> list[EntityID]:
        """Return all entity ids in an area (optionally filtered to one domain)."""
        return self.entities(area=area, domain=domain)

    def devices_in_area(self, area: str) -> list[Device]:
        """Return all devices in an area."""
        return self.devices(area=area)

    def entities_with_label(self, label: str, *, domain: str | None = None) -> list[EntityID]:
        """Return all entity ids carrying a label (optionally filtered to one domain)."""
        return self.entities(label=label, domain=domain)

    # --- Internal resolution helpers ---

    def __resolve_area(self, name_or_id: str) -> Area | None:
        areas = self._require_hass().get_registry_areas()
        if name_or_id in areas:
            return areas[name_or_id]
        needle = name_or_id.casefold()
        for area in areas.values():
            if area.name.casefold() == needle:
                return area
            if any(alias.casefold() == needle for alias in area.aliases):
                return area
        return None

    def __resolve_floor(self, name_or_id: str) -> Floor | None:
        floors = self._require_hass().get_registry_floors()
        if name_or_id in floors:
            return floors[name_or_id]
        needle = name_or_id.casefold()
        for floor in floors.values():
            if floor.name.casefold() == needle:
                return floor
            if any(alias.casefold() == needle for alias in floor.aliases):
                return floor
        return None

    def __resolve_label(self, name_or_id: str) -> Label | None:
        labels = self._require_hass().get_registry_labels()
        if name_or_id in labels:
            return labels[name_or_id]
        needle = name_or_id.casefold()
        for label in labels.values():
            if label.name.casefold() == needle:
                return label
        return None

    def __resolve_device_id(self, device: str | None) -> str | None:
        if device is None:
            return None
        devices = self._require_hass().get_registry_devices()
        if device in devices:
            return device
        # Allow resolving a device by its display name for ergonomics.
        needle = device.casefold()
        for candidate in devices.values():
            if candidate.display_name is not None and candidate.display_name.casefold() == needle:
                return candidate.id
        # Return the raw string so a non-matching id still filters to empty
        # rather than silently ignoring the filter.
        return device

    def __label_id_or_none(self, label: str | None) -> str | None:
        if label is None:
            return None
        resolved = self.__resolve_label(label)
        # Fall back to the raw value so an unknown label filters to empty.
        return resolved.id if resolved is not None else label

    def __area_ids_for_filters(self, *, area: str | None, floor: str | None) -> set[str] | None:
        """Compute the set of area ids implied by the area and/or floor filters.

        Returns ``None`` when neither filter is set (meaning "no area
        constraint"). When both are set, the result is their intersection.
        """
        if area is None and floor is None:
            return None

        ids: set[str] | None = None

        if area is not None:
            resolved_area = self.__resolve_area(area)
            ids = {resolved_area.id} if resolved_area is not None else set()

        if floor is not None:
            floor_area_ids = {a.id for a in self.areas_on_floor(floor)}
            ids = floor_area_ids if ids is None else (ids & floor_area_ids)

        return ids
