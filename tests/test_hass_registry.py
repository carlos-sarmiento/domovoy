"""Tests for registry access (areas/floors/labels/devices/entities).

Covers:
- HassCore registry cache priming from mocked WS list commands.
- Event-driven invalidation via `*_registry_updated` firehose events.
- Reconnect re-fetch.
- Refresh failures keeping the previous snapshot intact.
- RegistryHelper read APIs and expansion helpers.
- HA-disabled mode raising DomovoyHassNotEnabledError.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass.api import HassApiConnectionState
from domovoy.plugins.hass.core import HassCore
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
from domovoy.plugins.hass.exceptions import HassApiConnectionError
from domovoy.plugins.hass.registry import (
    Area,
    Device,
    EntityRegistryEntry,
    Floor,
    Label,
    RegistryHelper,
)

# --- Fixture registry payloads (mirroring HA WS list-response shapes) ---

AREAS = [
    {
        "area_id": "basement",
        "name": "Basement",
        "floor_id": "downstairs",
        "labels": ["critical"],
        "aliases": ["Cellar"],
    },
    {"area_id": "kitchen", "name": "Kitchen", "floor_id": "ground", "labels": [], "aliases": []},
    {"area_id": "attic", "name": "Attic", "floor_id": "downstairs", "labels": [], "aliases": []},
]

FLOORS = [
    {"floor_id": "downstairs", "name": "Downstairs", "level": -1, "aliases": []},
    {"floor_id": "ground", "name": "Ground Floor", "level": 0, "aliases": ["Main"]},
]

LABELS = [
    {"label_id": "critical", "name": "Critical", "color": "red", "icon": None, "description": "important"},
    {"label_id": "exterior", "name": "Exterior", "color": None, "icon": None, "description": None},
]

DEVICES = [
    {
        "id": "dev_lamp",
        "name": "Basement Lamp",
        "name_by_user": None,
        "area_id": "basement",
        "labels": ["exterior"],
        "manufacturer": "Acme",
        "model": "L1",
    },
    {
        "id": "dev_fridge",
        "name": "Fridge",
        "name_by_user": "Kitchen Fridge",
        "area_id": "kitchen",
        "labels": [],
        "manufacturer": "Cool",
        "model": "F9",
    },
]

ENTITIES = [
    # Light in basement, linked to a device that's also in the basement.
    {
        "entity_id": "light.basement_lamp",
        "id": "e1",
        "device_id": "dev_lamp",
        "area_id": None,
        "labels": [],
        "platform": "hue",
        "unique_id": "abc",
        "name": None,
        "original_name": "Basement Lamp",
    },
    # Switch in basement via its own area_id (no device).
    {
        "entity_id": "switch.basement_pump",
        "id": "e2",
        "device_id": None,
        "area_id": "basement",
        "labels": ["critical"],
        "platform": "mqtt",
        "unique_id": "pump1",
    },
    # Kitchen sensor via device.
    {
        "entity_id": "sensor.fridge_temp",
        "id": "e3",
        "device_id": "dev_fridge",
        "area_id": None,
        "labels": [],
        "platform": "mqtt",
        "unique_id": "ft1",
        "hidden_by": "user",
    },
]


def make_core() -> tuple[HassCore, AsyncMock]:
    resources = MagicMock()
    resources.config = {"hass_url": "ws://localhost:8123", "hass_access_token": "token"}
    resources.start_dependent_apps_callback = AsyncMock()
    resources.stop_dependent_apps_callback = AsyncMock()

    event_publisher = MagicMock()
    event_publisher.publish_event = AsyncMock()

    core = HassCore(resources, event_publisher)

    mock_api = AsyncMock()
    mock_api.stop = MagicMock()
    mock_api.is_connected = MagicMock(return_value=True)
    core._HassCore__hass_api = mock_api  # type: ignore[attr-defined]
    core._HassCore__is_running = True  # type: ignore[attr-defined]

    return core, mock_api


def wire_list_registry(mock_api: AsyncMock) -> None:
    """Route mock_api.list_registry(command) to the right fixture list."""
    by_command = {
        "config/area_registry/list": AREAS,
        "config/floor_registry/list": FLOORS,
        "config/label_registry/list": LABELS,
        "config/device_registry/list": DEVICES,
        "config/entity_registry/list": ENTITIES,
    }

    async def _list(command: str) -> list[dict[str, Any]]:
        return by_command[command]

    mock_api.list_registry.side_effect = _list


def make_helper(core: HassCore) -> RegistryHelper:
    return RegistryHelper(core)


# --- Dataclass parsing ---


def test_area_from_dict_normalizes_missing_fields() -> None:
    area = Area.from_dict({"area_id": "x"})
    assert area.id == "x"
    assert area.name == ""
    assert area.labels == []
    assert area.aliases == []
    assert area.floor_id is None


def test_device_display_name_prefers_user_name() -> None:
    dev = Device.from_dict(DEVICES[1])
    assert dev.display_name == "Kitchen Fridge"
    dev2 = Device.from_dict(DEVICES[0])
    assert dev2.display_name == "Basement Lamp"


def test_entity_entry_flags_and_display_name() -> None:
    entry = EntityRegistryEntry.from_dict(ENTITIES[2])
    assert entry.is_hidden is True
    assert entry.is_disabled is False
    # No name/original_name on this entry -> display_name is None.
    assert entry.display_name is None
    assert entry.entity_id == get_type_instance_for_entity_id("sensor.fridge_temp")
    # ENTITIES[0] has original_name only -> display_name falls back to it.
    entry0 = EntityRegistryEntry.from_dict(ENTITIES[0])
    assert entry0.display_name == "Basement Lamp"


def test_label_and_floor_from_dict() -> None:
    label = Label.from_dict(LABELS[0])
    assert label.id == "critical"
    assert label.color == "red"
    floor = Floor.from_dict(FLOORS[0])
    assert floor.id == "downstairs"
    assert floor.level == -1


# --- Cache priming from WS commands ---


@pytest.mark.asyncio
async def test_refresh_all_registries_primes_cache() -> None:
    core, mock_api = make_core()
    wire_list_registry(mock_api)

    await core._HassCore__refresh_all_registries()  # type: ignore[attr-defined]

    assert set(core.get_registry_areas()) == {"basement", "kitchen", "attic"}
    assert set(core.get_registry_floors()) == {"downstairs", "ground"}
    assert set(core.get_registry_labels()) == {"critical", "exterior"}
    assert set(core.get_registry_devices()) == {"dev_lamp", "dev_fridge"}
    assert get_type_instance_for_entity_id("light.basement_lamp") in core.get_registry_entities()


@pytest.mark.asyncio
async def test_accessors_empty_before_priming() -> None:
    core, _ = make_core()
    assert core.get_registry_areas() == {}
    assert core.get_registry_entities() == {}


# --- Connect primes; reconnect re-fetches ---


@pytest.mark.asyncio
async def test_connected_handler_primes_registries() -> None:
    core, mock_api = make_core()
    wire_list_registry(mock_api)
    mock_api.subscribe_events.return_value = 1
    mock_api.get_states.return_value = []
    mock_api.send_command.return_value = {"is_hass_up": True}
    core._HassCore__reload_reason = "init"  # type: ignore[attr-defined]

    gen = core._HassCore__connection_generation  # type: ignore[attr-defined]
    await core._HassCore__connection_state_updated(  # type: ignore[attr-defined]
        HassApiConnectionState.CONNECTED,
        gen,
    )

    assert set(core.get_registry_areas()) == {"basement", "kitchen", "attic"}


@pytest.mark.asyncio
async def test_reconnect_refetches_registries() -> None:
    core, mock_api = make_core()
    mock_api.subscribe_events.return_value = 1
    mock_api.get_states.return_value = []
    mock_api.send_command.return_value = {"is_hass_up": True}

    # First connect: one area only.
    initial = {"config/area_registry/list": [AREAS[0]]}
    other_empty = {
        "config/floor_registry/list": [],
        "config/label_registry/list": [],
        "config/device_registry/list": [],
        "config/entity_registry/list": [],
    }

    async def first(command: str) -> list[dict[str, Any]]:
        return {**initial, **other_empty}[command]

    mock_api.list_registry.side_effect = first
    core._HassCore__reload_reason = "init"  # type: ignore[attr-defined]
    gen = core._HassCore__connection_generation  # type: ignore[attr-defined]
    await core._HassCore__connection_state_updated(HassApiConnectionState.CONNECTED, gen)  # type: ignore[attr-defined]
    assert set(core.get_registry_areas()) == {"basement"}

    # Reconnect: the registry now has all areas.
    wire_list_registry(mock_api)
    core._HassCore__reload_reason = "disconnected"  # type: ignore[attr-defined]
    await core._HassCore__connection_state_updated(HassApiConnectionState.CONNECTED, gen)  # type: ignore[attr-defined]
    assert set(core.get_registry_areas()) == {"basement", "kitchen", "attic"}


# --- Event-driven invalidation ---


@pytest.mark.asyncio
async def test_registry_updated_event_refreshes_only_that_registry() -> None:
    core, mock_api = make_core()
    wire_list_registry(mock_api)
    await core._HassCore__refresh_all_registries()  # type: ignore[attr-defined]

    mock_api.list_registry.reset_mock()

    # Now change what the area list returns, and fire the event.
    async def new_areas(command: str) -> list[dict[str, Any]]:
        if command == "config/area_registry/list":
            return [{"area_id": "garage", "name": "Garage"}]
        msg = "unexpected command"
        raise AssertionError(msg)

    mock_api.list_registry.side_effect = new_areas

    await core._HassCore__all_events_callback(  # type: ignore[attr-defined]
        "area_registry_updated",
        {"action": "create", "area_id": "garage"},
    )
    # The refresh is detached; let it run.
    await asyncio.sleep(0.02)

    assert set(core.get_registry_areas()) == {"garage"}
    # Only the area registry was re-listed.
    called_commands = {call.args[0] for call in mock_api.list_registry.call_args_list}
    assert called_commands == {"config/area_registry/list"}


@pytest.mark.asyncio
async def test_entity_registry_updated_event_refreshes_entities() -> None:
    core, mock_api = make_core()
    wire_list_registry(mock_api)
    await core._HassCore__refresh_all_registries()  # type: ignore[attr-defined]

    async def new_entities(command: str) -> list[dict[str, Any]]:
        assert command == "config/entity_registry/list"
        return [{"entity_id": "light.new_one", "id": "z", "device_id": None, "area_id": "kitchen", "labels": []}]

    mock_api.list_registry.side_effect = new_entities

    await core._HassCore__all_events_callback(  # type: ignore[attr-defined]
        "entity_registry_updated",
        {"action": "create", "entity_id": "light.new_one"},
    )
    await asyncio.sleep(0.02)

    assert get_type_instance_for_entity_id("light.new_one") in core.get_registry_entities()


@pytest.mark.asyncio
async def test_registry_event_burst_is_coalesced_into_one_fetch_in_flight() -> None:
    # HA fires one entity_registry_updated per entry during startup.
    # Fetching the whole registry per event ran hundreds of downloads at once
    # and got Domovoy disconnected for not keeping up.
    core, mock_api = make_core()
    in_flight = 0
    max_in_flight = 0
    calls = 0

    async def slow_entities(command: str) -> list[dict[str, Any]]:
        nonlocal in_flight, max_in_flight, calls
        assert command == "config/entity_registry/list"
        calls += 1
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return [{"entity_id": f"light.e{calls}", "id": "z", "device_id": None, "area_id": None, "labels": []}]

    mock_api.list_registry.side_effect = slow_entities

    async def burst() -> None:
        for i in range(200):
            await core._HassCore__all_events_callback(  # type: ignore[attr-defined]
                "entity_registry_updated",
                {"action": "update", "entity_id": f"light.e{i}"},
            )

    await burst()
    await asyncio.sleep(0.01)  # first fetch is now in flight
    await burst()  # more changes arrive mid-fetch
    await asyncio.sleep(0.2)

    assert max_in_flight == 1
    # One fetch for the first burst, one trailing fetch for the second.
    assert calls == 2
    assert get_type_instance_for_entity_id("light.e2") in core.get_registry_entities()


# --- Refresh failure keeps previous snapshot ---


@pytest.mark.asyncio
async def test_refresh_failure_keeps_previous_snapshot() -> None:
    core, mock_api = make_core()
    wire_list_registry(mock_api)
    await core._HassCore__refresh_all_registries()  # type: ignore[attr-defined]
    assert set(core.get_registry_areas()) == {"basement", "kitchen", "attic"}

    # A failing refresh must not clear the cache.
    mock_api.list_registry.side_effect = HassApiConnectionError()
    await core.refresh_registry("area")

    assert set(core.get_registry_areas()) == {"basement", "kitchen", "attic"}


@pytest.mark.asyncio
async def test_refresh_unknown_registry_raises() -> None:
    core, _ = make_core()
    with pytest.raises(ValueError, match="Unknown registry"):
        await core.refresh_registry("nope")


# --- RegistryHelper read APIs ---


@pytest.fixture
async def primed_helper() -> RegistryHelper:
    core, mock_api = make_core()
    wire_list_registry(mock_api)
    await core._HassCore__refresh_all_registries()  # type: ignore[attr-defined]
    return make_helper(core)


@pytest.mark.asyncio
async def test_areas_floors_labels_listings(primed_helper: RegistryHelper) -> None:
    assert {a.id for a in primed_helper.areas()} == {"basement", "kitchen", "attic"}
    assert {f.id for f in primed_helper.floors()} == {"downstairs", "ground"}
    assert {label.id for label in primed_helper.labels()} == {"critical", "exterior"}
    assert {d.id for d in primed_helper.all_devices()} == {"dev_lamp", "dev_fridge"}


@pytest.mark.asyncio
async def test_area_lookup_by_id_name_alias(primed_helper: RegistryHelper) -> None:
    assert primed_helper.area("basement") is not None
    assert primed_helper.area("Basement").id == "basement"  # type: ignore[union-attr]
    assert primed_helper.area("cellar").id == "basement"  # alias, case-insensitive  # type: ignore[union-attr]
    assert primed_helper.area("nonexistent") is None


@pytest.mark.asyncio
async def test_floor_and_label_lookup(primed_helper: RegistryHelper) -> None:
    assert primed_helper.floor("Ground Floor").id == "ground"  # type: ignore[union-attr]
    assert primed_helper.floor("main").id == "ground"  # alias  # type: ignore[union-attr]
    assert primed_helper.label("critical").name == "Critical"  # type: ignore[union-attr]
    assert primed_helper.label("Exterior").id == "exterior"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_device_and_entity_lookup(primed_helper: RegistryHelper) -> None:
    assert primed_helper.device("dev_lamp").name == "Basement Lamp"  # type: ignore[union-attr]
    assert primed_helper.device("missing") is None
    entry = primed_helper.entity("switch.basement_pump")
    assert entry is not None
    assert entry.area_id == "basement"
    assert entry.labels == ["critical"]
    # Accepts EntityID too.
    entry2 = primed_helper.entity(get_type_instance_for_entity_id("switch.basement_pump"))
    assert entry2 == entry


@pytest.mark.asyncio
async def test_areas_on_floor(primed_helper: RegistryHelper) -> None:
    ids = {a.id for a in primed_helper.areas_on_floor("downstairs")}
    assert ids == {"basement", "attic"}
    assert primed_helper.areas_on_floor("nonexistent") == []


# --- Expansion helpers ---


@pytest.mark.asyncio
async def test_entities_in_area_includes_direct_and_via_device(primed_helper: RegistryHelper) -> None:
    ids = {str(e) for e in primed_helper.entities_in_area("basement")}
    # light.basement_lamp is in basement via its device; switch.basement_pump directly.
    assert ids == {"light.basement_lamp", "switch.basement_pump"}


@pytest.mark.asyncio
async def test_entities_in_area_with_domain_filter(primed_helper: RegistryHelper) -> None:
    ids = {str(e) for e in primed_helper.entities_in_area("basement", domain="light")}
    assert ids == {"light.basement_lamp"}


@pytest.mark.asyncio
async def test_entities_by_floor(primed_helper: RegistryHelper) -> None:
    ids = {str(e) for e in primed_helper.entities(floor="downstairs")}
    # Both basement entities; attic has none.
    assert ids == {"light.basement_lamp", "switch.basement_pump"}


@pytest.mark.asyncio
async def test_entities_with_label_direct_and_via_device(primed_helper: RegistryHelper) -> None:
    # 'critical' is a direct label on switch.basement_pump.
    assert {str(e) for e in primed_helper.entities_with_label("critical")} == {"switch.basement_pump"}
    # 'exterior' is on the device dev_lamp -> light.basement_lamp inherits it.
    assert {str(e) for e in primed_helper.entities_with_label("exterior")} == {"light.basement_lamp"}


@pytest.mark.asyncio
async def test_entities_by_device(primed_helper: RegistryHelper) -> None:
    ids = {str(e) for e in primed_helper.entities(device="dev_fridge")}
    assert ids == {"sensor.fridge_temp"}
    # Device resolvable by display name too.
    ids2 = {str(e) for e in primed_helper.entities(device="Kitchen Fridge")}
    assert ids2 == {"sensor.fridge_temp"}


@pytest.mark.asyncio
async def test_entities_unknown_filter_yields_empty(primed_helper: RegistryHelper) -> None:
    assert primed_helper.entities(area="does-not-exist") == []
    assert primed_helper.entities(label="does-not-exist") == []


@pytest.mark.asyncio
async def test_entities_combined_filters_intersect(primed_helper: RegistryHelper) -> None:
    # area=basement AND domain=switch -> only the pump.
    ids = {str(e) for e in primed_helper.entities(area="basement", domain="switch")}
    assert ids == {"switch.basement_pump"}
    # area=basement AND floor=ground -> empty (basement is downstairs).
    assert primed_helper.entities(area="basement", floor="ground") == []


@pytest.mark.asyncio
async def test_devices_in_area_and_by_label(primed_helper: RegistryHelper) -> None:
    assert {d.id for d in primed_helper.devices_in_area("basement")} == {"dev_lamp"}
    assert {d.id for d in primed_helper.devices(label="exterior")} == {"dev_lamp"}
    assert {d.id for d in primed_helper.devices(floor="ground")} == {"dev_fridge"}


# --- HA-disabled mode ---


def test_ha_disabled_raises_on_all_methods() -> None:
    helper = RegistryHelper(None)
    with pytest.raises(DomovoyHassNotEnabledError):
        helper.areas()
    with pytest.raises(DomovoyHassNotEnabledError):
        helper.floors()
    with pytest.raises(DomovoyHassNotEnabledError):
        helper.labels()
    with pytest.raises(DomovoyHassNotEnabledError):
        helper.all_devices()
    with pytest.raises(DomovoyHassNotEnabledError):
        helper.entities(area="x")
    with pytest.raises(DomovoyHassNotEnabledError):
        helper.device("x")
    with pytest.raises(DomovoyHassNotEnabledError):
        helper.entity("light.x")


def test_hass_plugin_exposes_registry_when_disabled() -> None:
    from domovoy.plugins.hass import HassPlugin

    wrapper = MagicMock()
    plugin = HassPlugin("test", wrapper, None)
    assert isinstance(plugin.registry, RegistryHelper)
    with pytest.raises(DomovoyHassNotEnabledError):
        plugin.registry.areas()
