"""Tests for Presence and zone helpers.

Covers:
- is_home() for person/device_tracker entities
- anyone_home() detection
- who_is_in(zone) enumeration
- listen_zone() arrival and departure detection
- Zone name state matching and transitions
"""

from __future__ import annotations

import asyncio
import datetime
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.core import EntityState
from domovoy.plugins.hass.domains import DeviceTrackerEntity, PersonEntity, ZoneEntity
from domovoy.plugins.hass.presence import PresenceHelper
from domovoy.plugins.hass.types import EntityID


class FakeHassCoreWithEntities:
    """FakeHassCore with controllable entity state and IDs."""

    def __init__(self) -> None:
        self.entities: dict[EntityID, EntityState] = {}
        self.all_entity_ids: set[EntityID] = set()

    def get_state(self, entity_id: EntityID) -> EntityState | None:
        return self.entities.get(entity_id)

    def entity_exists_in_cache(self, entity_id: EntityID) -> bool:
        return entity_id in self.entities

    def get_all_entity_ids(self) -> frozenset[EntityID]:
        return frozenset(self.all_entity_ids)

    def get_all_entities(self) -> list[EntityState]:
        return list(self.entities.values())

    def get_entity_id_by_attribute(self, _attr: str, _val: str) -> list[EntityID]:
        return []

    async def call_service(self, **kwargs: Any) -> None:
        pass

    async def subscribe_trigger(self, callback: Any, trigger: Any) -> int:
        return 1

    async def unsubscribe_trigger(self, subscription_id: int) -> None:
        pass

    async def get_service_definitions(self) -> dict[str, Any]:
        return {}

    def add_entity(self, entity_id: EntityID, state: str) -> None:
        """Add an entity to the cache with the given state."""
        entity_state = EntityState(
            entity_id=entity_id,
            state=state,
            attributes={},
            last_changed=datetime.datetime.now(datetime.timezone.utc),
            last_updated=datetime.datetime.now(datetime.timezone.utc),
            raw_data={},
        )
        self.entities[entity_id] = entity_state
        self.all_entity_ids.add(entity_id)

    def update_entity_state(self, entity_id: EntityID, state: str) -> None:
        """Update an entity's state in the cache."""
        if entity_id in self.entities:
            old = self.entities[entity_id]
            self.entities[entity_id] = EntityState(
                entity_id=entity_id,
                state=state,
                attributes=old.attributes,
                last_changed=datetime.datetime.now(datetime.timezone.utc),
                last_updated=datetime.datetime.now(datetime.timezone.utc),
                raw_data=old.raw_data,
            )


# ---------------------------------------------------------------------------
# is_home() - Person/Device Tracker Home Detection
# ---------------------------------------------------------------------------


def test_is_home_returns_true_for_home_state(mock_app_wrapper: Any) -> None:
    """is_home() must return True when state is 'home'."""
    hass_core = FakeHassCoreWithEntities()
    carlos = PersonEntity("person.carlos")
    hass_core.add_entity(carlos, "home")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    assert plugin.presence.is_home(carlos) is True


def test_is_home_returns_false_for_not_home_state(mock_app_wrapper: Any) -> None:
    """is_home() must return False when state is 'not_home'."""
    hass_core = FakeHassCoreWithEntities()
    carlos = PersonEntity("person.carlos")
    hass_core.add_entity(carlos, "not_home")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    assert plugin.presence.is_home(carlos) is False


def test_is_home_returns_true_for_zone_state(mock_app_wrapper: Any) -> None:
    """is_home() must return True when state matches a zone name."""
    hass_core = FakeHassCoreWithEntities()
    carlos = PersonEntity("person.carlos")
    school_zone = ZoneEntity("zone.school")

    hass_core.add_entity(carlos, "school")
    hass_core.add_entity(school_zone, "school")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    assert plugin.presence.is_home(carlos) is True


def test_is_home_returns_false_for_missing_entity(mock_app_wrapper: Any) -> None:
    """is_home() must return False when entity doesn't exist."""
    hass_core = FakeHassCoreWithEntities()
    carlos = PersonEntity("person.carlos")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    assert plugin.presence.is_home(carlos) is False


def test_is_home_with_device_tracker(mock_app_wrapper: Any) -> None:
    """is_home() must work with DeviceTrackerEntity."""
    hass_core = FakeHassCoreWithEntities()
    phone = DeviceTrackerEntity("device_tracker.carlos_phone")
    hass_core.add_entity(phone, "home")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    assert plugin.presence.is_home(phone) is True


# ---------------------------------------------------------------------------
# anyone_home() - Aggregate Home Detection
# ---------------------------------------------------------------------------


def test_anyone_home_returns_true_when_one_home(mock_app_wrapper: Any) -> None:
    """anyone_home() must return True if at least one person is home."""
    hass_core = FakeHassCoreWithEntities()
    carlos = PersonEntity("person.carlos")
    alice = PersonEntity("person.alice")

    hass_core.add_entity(carlos, "home")
    hass_core.add_entity(alice, "not_home")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    assert plugin.presence.anyone_home() is True


def test_anyone_home_returns_false_when_all_away(mock_app_wrapper: Any) -> None:
    """anyone_home() must return False when all people are not_home."""
    hass_core = FakeHassCoreWithEntities()
    carlos = PersonEntity("person.carlos")
    alice = PersonEntity("person.alice")

    hass_core.add_entity(carlos, "not_home")
    hass_core.add_entity(alice, "not_home")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    assert plugin.presence.anyone_home() is False


def test_anyone_home_returns_true_for_zone_occupancy(mock_app_wrapper: Any) -> None:
    """anyone_home() must return True when someone is in a zone."""
    hass_core = FakeHassCoreWithEntities()
    carlos = PersonEntity("person.carlos")
    school = ZoneEntity("zone.school")

    hass_core.add_entity(carlos, "school")
    hass_core.add_entity(school, "school")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    assert plugin.presence.anyone_home() is True


def test_anyone_home_ignores_non_person_entities(mock_app_wrapper: Any) -> None:
    """anyone_home() must only check person and device_tracker entities."""
    hass_core = FakeHassCoreWithEntities()
    light = MagicMock(spec=EntityID)
    light.get_domain.return_value = "light"

    carlos = PersonEntity("person.carlos")

    hass_core.add_entity(carlos, "not_home")
    hass_core.all_entity_ids.add(light)  # Non-person entity

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    assert plugin.presence.anyone_home() is False


def test_anyone_home_handles_missing_entities_gracefully(mock_app_wrapper: Any) -> None:
    """anyone_home() must handle missing entities without crashing."""
    hass_core = FakeHassCoreWithEntities()
    carlos = PersonEntity("person.carlos")
    alice = PersonEntity("person.alice")

    # Only add carlos; alice is missing
    hass_core.add_entity(carlos, "home")
    hass_core.all_entity_ids.add(alice)  # Register without actual state

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    assert plugin.presence.anyone_home() is True


# ---------------------------------------------------------------------------
# who_is_in(zone) - Zone Occupancy Enumeration
# ---------------------------------------------------------------------------


def test_who_is_in_returns_occupants(mock_app_wrapper: Any) -> None:
    """who_is_in(zone) must return all people/trackers in that zone."""
    hass_core = FakeHassCoreWithEntities()
    school = ZoneEntity("zone.school")
    carlos = PersonEntity("person.carlos")
    alice = PersonEntity("person.alice")
    work = ZoneEntity("zone.work")

    hass_core.add_entity(school, "school")
    hass_core.add_entity(carlos, "school")
    hass_core.add_entity(alice, "work")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    occupants = plugin.presence.who_is_in(school)

    assert len(occupants) == 1
    assert str(occupants[0]) == "person.carlos" or occupants[0].get_entity_name() == "carlos"


def test_who_is_in_returns_empty_for_empty_zone(mock_app_wrapper: Any) -> None:
    """who_is_in(zone) must return empty list when no one is in zone."""
    hass_core = FakeHassCoreWithEntities()
    school = ZoneEntity("zone.school")
    carlos = PersonEntity("person.carlos")

    hass_core.add_entity(school, "school")
    hass_core.add_entity(carlos, "not_home")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    occupants = plugin.presence.who_is_in(school)

    assert len(occupants) == 0


def test_who_is_in_handles_device_trackers(mock_app_wrapper: Any) -> None:
    """who_is_in(zone) must include device_tracker entities."""
    hass_core = FakeHassCoreWithEntities()
    school = ZoneEntity("zone.school")
    phone = DeviceTrackerEntity("device_tracker.carlos_phone")

    hass_core.add_entity(school, "school")
    hass_core.add_entity(phone, "school")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    occupants = plugin.presence.who_is_in(school)

    assert len(occupants) == 1
    assert str(occupants[0]) == "device_tracker.carlos_phone" or occupants[0].get_entity_name() == "carlos_phone"


def test_who_is_in_handles_missing_entities(mock_app_wrapper: Any) -> None:
    """who_is_in(zone) must handle missing entities without crashing."""
    hass_core = FakeHassCoreWithEntities()
    school = ZoneEntity("zone.school")
    carlos = PersonEntity("person.carlos")
    alice = PersonEntity("person.alice")

    hass_core.add_entity(school, "school")
    hass_core.add_entity(carlos, "school")
    hass_core.all_entity_ids.add(alice)  # Register without state

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    occupants = plugin.presence.who_is_in(school)

    assert len(occupants) == 1
    assert str(occupants[0]) == "person.carlos" or occupants[0].get_entity_name() == "carlos"


# ---------------------------------------------------------------------------
# listen_zone() - Zone Transitions
# ---------------------------------------------------------------------------


async def test_listen_zone_fires_on_enter(mock_app_wrapper: Any) -> None:
    """listen_zone() on_enter callback must fire when entering zone."""
    hass_core = FakeHassCoreWithEntities()
    carlos = PersonEntity("person.carlos")
    school = ZoneEntity("zone.school")

    hass_core.add_entity(school, "school")
    hass_core.add_entity(carlos, "not_home")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    entered = False

    def on_enter() -> None:
        nonlocal entered
        entered = True

    # Inject fake callbacks plugin
    fake_callbacks = MagicMock()
    registered_cbs: list[Any] = []

    def mock_listen(entity_id: Any, cb: Any, *, immediate: bool = False) -> str:
        registered_cbs.append(cb)
        return "listener-1"

    fake_callbacks.listen_state_extended = mock_listen
    plugin._HassPlugin__callbacks = fake_callbacks  # type: ignore[attr-defined]
    plugin.presence.register_callbacks_plugin(fake_callbacks)

    await plugin.presence.listen_zone(carlos, school, on_enter=on_enter)

    assert registered_cbs, "Listener was not registered"
    cb = registered_cbs[0]

    # Simulate state change: not_home -> school
    await cb(carlos, "state", "not_home", "school")

    assert entered is True


async def test_listen_zone_fires_on_leave(mock_app_wrapper: Any) -> None:
    """listen_zone() on_leave callback must fire when leaving zone."""
    hass_core = FakeHassCoreWithEntities()
    carlos = PersonEntity("person.carlos")
    school = ZoneEntity("zone.school")

    hass_core.add_entity(school, "school")
    hass_core.add_entity(carlos, "school")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    left = False

    def on_leave() -> None:
        nonlocal left
        left = True

    fake_callbacks = MagicMock()
    registered_cbs: list[Any] = []

    def mock_listen(entity_id: Any, cb: Any, *, immediate: bool = False) -> str:
        registered_cbs.append(cb)
        return "listener-1"

    fake_callbacks.listen_state_extended = mock_listen
    plugin._HassPlugin__callbacks = fake_callbacks  # type: ignore[attr-defined]
    plugin.presence.register_callbacks_plugin(fake_callbacks)

    await plugin.presence.listen_zone(carlos, school, on_leave=on_leave)

    assert registered_cbs, "Listener was not registered"
    cb = registered_cbs[0]

    # Simulate state change: school -> not_home
    await cb(carlos, "state", "school", "not_home")

    assert left is True


async def test_listen_zone_ignores_zone_to_zone_transitions(
    mock_app_wrapper: Any,
) -> None:
    """listen_zone() must not fire on zone-to-zone transitions within same zone."""
    hass_core = FakeHassCoreWithEntities()
    carlos = PersonEntity("person.carlos")
    school = ZoneEntity("zone.school")

    hass_core.add_entity(school, "school")
    hass_core.add_entity(carlos, "school")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    entered = False
    left = False

    def on_enter() -> None:
        nonlocal entered
        entered = True

    def on_leave() -> None:
        nonlocal left
        left = True

    fake_callbacks = MagicMock()
    registered_cbs: list[Any] = []

    def mock_listen(entity_id: Any, cb: Any, *, immediate: bool = False) -> str:
        registered_cbs.append(cb)
        return "listener-1"

    fake_callbacks.listen_state_extended = mock_listen
    plugin._HassPlugin__callbacks = fake_callbacks  # type: ignore[attr-defined]
    plugin.presence.register_callbacks_plugin(fake_callbacks)

    await plugin.presence.listen_zone(carlos, school, on_enter=on_enter, on_leave=on_leave)

    assert registered_cbs, "Listener was not registered"
    cb = registered_cbs[0]

    # Simulate different zone transitions (not the school zone)
    await cb(carlos, "state", "work", "home")

    # Should not fire since we're monitoring 'school' zone only
    assert entered is False
    assert left is False


async def test_listen_zone_supports_async_callbacks(mock_app_wrapper: Any) -> None:
    """listen_zone() must support async on_enter and on_leave callbacks."""
    hass_core = FakeHassCoreWithEntities()
    carlos = PersonEntity("person.carlos")
    school = ZoneEntity("zone.school")

    hass_core.add_entity(school, "school")
    hass_core.add_entity(carlos, "not_home")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    entered = False

    async def async_on_enter() -> None:
        nonlocal entered
        await asyncio.sleep(0)
        entered = True

    fake_callbacks = MagicMock()
    registered_cbs: list[Any] = []

    def mock_listen(entity_id: Any, cb: Any, *, immediate: bool = False) -> str:
        registered_cbs.append(cb)
        return "listener-1"

    fake_callbacks.listen_state_extended = mock_listen
    plugin._HassPlugin__callbacks = fake_callbacks  # type: ignore[attr-defined]
    plugin.presence.register_callbacks_plugin(fake_callbacks)

    await plugin.presence.listen_zone(carlos, school, on_enter=async_on_enter)

    assert registered_cbs, "Listener was not registered"
    cb = registered_cbs[0]

    # Simulate state change: not_home -> school
    await cb(carlos, "state", "not_home", "school")

    assert entered is True


async def test_listen_zone_returns_listener_ids(mock_app_wrapper: Any) -> None:
    """listen_zone() must return listener IDs for later cancellation."""
    hass_core = FakeHassCoreWithEntities()
    carlos = PersonEntity("person.carlos")
    school = ZoneEntity("zone.school")

    hass_core.add_entity(school, "school")
    hass_core.add_entity(carlos, "not_home")

    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]

    async def noop() -> None:
        pass

    fake_callbacks = MagicMock()

    def mock_listen(entity_id: Any, cb: Any, *, immediate: bool = False) -> str:
        return "listener-42"

    fake_callbacks.listen_state_extended = mock_listen
    plugin._HassPlugin__callbacks = fake_callbacks  # type: ignore[attr-defined]
    plugin.presence.register_callbacks_plugin(fake_callbacks)

    listener_ids = await plugin.presence.listen_zone(carlos, school, on_enter=noop)

    assert listener_ids == ["listener-42"]
