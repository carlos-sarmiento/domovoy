"""Tests for Entity removal and orphan cleanup API.

Covers:
- list_orphaned_servent_entities(): dry-run reporting without calling any service
- cleanup_orphaned_devices(): dry_run=True (no service call) and dry_run=False
  (calls servents.cleanup_devices)
- remove_entity(): calls servents.remove_entity, missing id, active entity
  force=False / force=True paths
"""

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.app_infra import AppStatus
from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass.core import EntityState
from domovoy.plugins.hass.registry import EntityRegistryEntry
from domovoy.plugins.servents import ServentsPlugin
from domovoy.plugins.servents.entities import ServEntSensor
from domovoy.plugins.servents.exceptions import (
    ServentNotFoundError,
    ServentRemovalError,
)


def _make_entity_state(entity_id_str: str, servent_id: str | None = None) -> EntityState:
    """Build a minimal EntityState for test purposes."""
    from domovoy.plugins.hass.entity_id import EntityID
    from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
    import datetime

    eid = get_type_instance_for_entity_id(entity_id_str)
    attrs: dict[str, Any] = {}
    if servent_id is not None:
        attrs["servent_id"] = servent_id
    return EntityState(
        entity_id=eid,
        state="on",
        last_changed=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        last_updated=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        attributes=attrs,
        context={},
        raw_data={},
    )


def _servent_unique_id(servent_id: str) -> str:
    """Return the ServEnts component's frozen registry unique_id."""
    return f"sensor-{servent_id}"


def _make_registry_entry(
    entity_id_str: str,
    platform: str = "servents",
    unique_id: str | None = None,
) -> EntityRegistryEntry:
    """Build a minimal EntityRegistryEntry for test purposes."""
    from domovoy.plugins.hass.domains import get_type_instance_for_entity_id

    eid = get_type_instance_for_entity_id(entity_id_str)
    return EntityRegistryEntry(
        entity_id=eid,
        platform=platform,
        unique_id=unique_id,
    )


def _make_servents_plugin() -> tuple[ServentsPlugin, MagicMock, MagicMock, MagicMock]:
    """Create a ServentsPlugin with fully mocked dependencies (mirrors test_servent_inventory)."""
    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()
    wrapper.status = AppStatus.RUNNING

    plugin = ServentsPlugin("servents_v2", wrapper)

    mock_hass = MagicMock()
    mock_callbacks = MagicMock()
    mock_meta = MagicMock()
    mock_meta.get_app_name.return_value = "test_app"
    mock_meta.get_module_name.return_value = "test_module"
    mock_meta.get_class_name.return_value = "TestClass"

    plugin_for_test = cast("Any", plugin)
    plugin_for_test._ServentsPlugin__hass = mock_hass
    plugin_for_test._ServentsPlugin__callbacks = mock_callbacks
    plugin_for_test._ServentsPlugin__meta = mock_meta

    plugin.post_prepare()

    return plugin, mock_hass, mock_callbacks, mock_meta


# ---------------------------------------------------------------------------
# list_orphaned_servent_entities
# ---------------------------------------------------------------------------


class TestListOrphanedServentEntities:
    """Tests for the dry-run orphan reporter."""

    def test_no_registry_entries_returns_empty(self) -> None:
        """No entries in the HA registry → no orphans."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.get_all_entities.return_value = []
        mock_hass.registry.all_entities.return_value = []

        result = plugin.list_orphaned_servent_entities()

        assert result == []
        # Must NOT call any mutating service.
        mock_hass.services.servents.cleanup_devices.assert_not_called()

    def test_only_non_servents_entries_returns_empty(self) -> None:
        """Registry entries from other platforms are ignored."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.get_all_entities.return_value = []
        mock_hass.registry.all_entities.return_value = [
            _make_registry_entry("sensor.foo", platform="homeassistant"),
            _make_registry_entry("switch.bar", platform="mqtt"),
        ]

        result = plugin.list_orphaned_servent_entities()

        assert result == []

    def test_live_entity_not_reported_as_orphan(self) -> None:
        """An entity that is active in the state cache is NOT an orphan."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        servent_id = "test_app-my_sensor"
        mock_hass.get_all_entities.return_value = [
            _make_entity_state("sensor.test_app_my_sensor", servent_id=servent_id),
        ]
        mock_hass.registry.all_entities.return_value = [
            _make_registry_entry("sensor.test_app_my_sensor", unique_id=_servent_unique_id(servent_id)),
        ]

        result = plugin.list_orphaned_servent_entities()

        assert result == []

    def test_entity_not_in_state_cache_is_orphan(self) -> None:
        """An entity in the registry with no live state cache entry is an orphan."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        servent_id = "deleted_app-old_sensor"
        mock_hass.get_all_entities.return_value = []  # empty state cache
        mock_hass.registry.all_entities.return_value = [
            _make_registry_entry("sensor.deleted_app_old_sensor", unique_id=_servent_unique_id(servent_id)),
        ]

        result = plugin.list_orphaned_servent_entities()

        assert len(result) == 1
        entry = result[0]
        assert entry["entity_id"] == "sensor.deleted_app_old_sensor"
        assert entry["servent_id"] == servent_id
        assert entry["platform"] == "servents"
        assert entry["unique_id"] == _servent_unique_id(servent_id)

    def test_mix_of_live_and_orphan(self) -> None:
        """Only orphaned entities (not in state cache) are returned."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        live_id = "test_app-live_sensor"
        orphan_id = "old_app-dead_sensor"

        mock_hass.get_all_entities.return_value = [
            _make_entity_state("sensor.test_app_live_sensor", servent_id=live_id),
        ]
        mock_hass.registry.all_entities.return_value = [
            _make_registry_entry("sensor.test_app_live_sensor", unique_id=_servent_unique_id(live_id)),
            _make_registry_entry("sensor.old_app_dead_sensor", unique_id=_servent_unique_id(orphan_id)),
        ]

        result = plugin.list_orphaned_servent_entities()

        assert len(result) == 1
        assert result[0]["servent_id"] == orphan_id

    def test_registry_entry_without_unique_id_reported_as_orphan(self) -> None:
        """A servents registry entry with no unique_id is always treated as an orphan."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.get_all_entities.return_value = []
        mock_hass.registry.all_entities.return_value = [
            _make_registry_entry("sensor.mystery", platform="servents", unique_id=None),
        ]

        result = plugin.list_orphaned_servent_entities()

        assert len(result) == 1
        assert result[0]["servent_id"] is None

    def test_does_not_call_any_service(self) -> None:
        """list_orphaned_servent_entities must never call a mutating service."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.get_all_entities.return_value = []
        mock_hass.registry.all_entities.return_value = [
            _make_registry_entry("sensor.ghost", unique_id=_servent_unique_id("some_app-ghost")),
        ]

        plugin.list_orphaned_servent_entities()

        # Confirm no service was called.
        mock_hass.services.servents.cleanup_devices.assert_not_called()


# ---------------------------------------------------------------------------
# cleanup_orphaned_devices
# ---------------------------------------------------------------------------


class TestCleanupOrphanedDevices:
    """Tests for the cleanup wrapper."""

    @pytest.mark.asyncio
    async def test_dry_run_true_does_not_call_service(self) -> None:
        """dry_run=True (default) returns the report without calling the component."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        orphan_id = "gone_app-sensor"
        mock_hass.get_all_entities.return_value = []
        mock_hass.registry.all_entities.return_value = [
            _make_registry_entry("sensor.gone_app_sensor", unique_id=_servent_unique_id(orphan_id)),
        ]
        mock_hass.services.servents.cleanup_devices = AsyncMock()

        report = await plugin.cleanup_orphaned_devices(dry_run=True)

        assert len(report) == 1
        assert report[0]["servent_id"] == orphan_id
        mock_hass.services.servents.cleanup_devices.assert_not_called()

    @pytest.mark.asyncio
    async def test_dry_run_false_calls_cleanup_service(self) -> None:
        """dry_run=False calls servents.cleanup_devices and returns the report."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        orphan_id = "gone_app-sensor"
        mock_hass.get_all_entities.return_value = []
        mock_hass.registry.all_entities.return_value = [
            _make_registry_entry("sensor.gone_app_sensor", unique_id=_servent_unique_id(orphan_id)),
        ]
        mock_hass.services = MagicMock()
        mock_hass.services.servents = MagicMock()
        mock_hass.services.servents.cleanup_devices = AsyncMock(return_value=None)

        report = await plugin.cleanup_orphaned_devices(dry_run=False)

        assert len(report) == 1
        assert report[0]["servent_id"] == orphan_id
        mock_hass.services.servents.cleanup_devices.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_dry_run_true_no_orphans_returns_empty(self) -> None:
        """When no orphans exist, dry_run=True returns an empty list."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        live_id = "test_app-live"
        mock_hass.get_all_entities.return_value = [
            _make_entity_state("sensor.test_app_live", servent_id=live_id),
        ]
        mock_hass.registry.all_entities.return_value = [
            _make_registry_entry("sensor.test_app_live", unique_id=_servent_unique_id(live_id)),
        ]
        mock_hass.services.servents.cleanup_devices = AsyncMock()

        report = await plugin.cleanup_orphaned_devices(dry_run=True)

        assert report == []
        mock_hass.services.servents.cleanup_devices.assert_not_called()

    @pytest.mark.asyncio
    async def test_report_returned_matches_list_orphaned(self) -> None:
        """cleanup_orphaned_devices returns the same data as list_orphaned_servent_entities."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        orphan_id = "old_app-thing"
        mock_hass.get_all_entities.return_value = []
        mock_hass.registry.all_entities.return_value = [
            _make_registry_entry("binary_sensor.old_app_thing", unique_id=_servent_unique_id(orphan_id)),
        ]
        mock_hass.services.servents.cleanup_devices = AsyncMock()

        dry_report = await plugin.cleanup_orphaned_devices(dry_run=True)
        direct_report = plugin.list_orphaned_servent_entities()

        # The reports must be identical.
        assert dry_report == direct_report


# ---------------------------------------------------------------------------
# remove_entity
# ---------------------------------------------------------------------------


class TestRemoveEntity:
    """Tests for per-entity removal."""

    @pytest.mark.asyncio
    async def test_missing_servent_id_raises_not_found(self) -> None:
        """Requesting removal of an unknown servent_id raises ServentNotFoundError."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.registry.all_entities.return_value = []
        mock_hass.get_entity_id_by_attribute.return_value = []

        with pytest.raises(ServentNotFoundError):
            await plugin.remove_entity("nonexistent-sensor")

    @pytest.mark.asyncio
    async def test_active_entity_without_force_raises_removal_error(self) -> None:
        """An entity owned by this app and force=False → ServentRemovalError."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        # Register a mock entity in the plugin's inventory.
        servent_id = "test_app-active_sensor"
        entity_config = MagicMock()
        entity_config.servent_id = servent_id
        entity_config.name = "Active Sensor"
        device_config = MagicMock()
        device_config.device_id = "test_app"

        sensor = ServEntSensor(mock_hass, servent_id, entity_config, device_config)
        plugin._register_entity(sensor)

        # The entity is in the registry and state cache.
        mock_hass.registry.all_entities.return_value = [
            _make_registry_entry("sensor.test_app_active_sensor", unique_id=_servent_unique_id(servent_id)),
        ]
        mock_hass.get_entity_id_by_attribute.return_value = ["sensor.test_app_active_sensor"]

        with pytest.raises(ServentRemovalError, match="actively owned"):
            await plugin.remove_entity(servent_id, force=False)

    @pytest.mark.asyncio
    async def test_active_entity_with_force_calls_remove_service(self) -> None:
        """force=True bypasses the ownership guard and calls the component service."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        servent_id = "test_app-active_sensor"
        entity_config = MagicMock()
        entity_config.servent_id = servent_id
        entity_config.name = "Active Sensor"
        device_config = MagicMock()
        device_config.device_id = "test_app"

        sensor = ServEntSensor(mock_hass, servent_id, entity_config, device_config)
        plugin._register_entity(sensor)

        mock_hass.registry.all_entities.return_value = [
            _make_registry_entry("sensor.test_app_active_sensor", unique_id=_servent_unique_id(servent_id)),
        ]
        mock_hass.get_entity_id_by_attribute.return_value = ["sensor.test_app_active_sensor"]
        mock_hass.services.servents.remove_entity = AsyncMock(return_value=None)

        await plugin.remove_entity(servent_id, force=True)

        mock_hass.services.servents.remove_entity.assert_awaited_once_with(servent_id=servent_id)
        assert plugin.get_owned_entities() == []

    @pytest.mark.asyncio
    async def test_orphan_entity_calls_remove_service(self) -> None:
        """An orphaned entity in the registry calls the component service."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        orphan_id = "old_app-dead_sensor"
        mock_hass.registry.all_entities.return_value = [
            _make_registry_entry("sensor.old_app_dead_sensor", unique_id=_servent_unique_id(orphan_id)),
        ]
        # State-cache has it too (it is live in HA but no Domovoy app owns it).
        mock_hass.get_entity_id_by_attribute.return_value = ["sensor.old_app_dead_sensor"]
        mock_hass.services.servents.remove_entity = AsyncMock(return_value=None)

        await plugin.remove_entity(orphan_id)

        mock_hass.services.servents.remove_entity.assert_awaited_once_with(servent_id=orphan_id)

    @pytest.mark.asyncio
    async def test_found_only_in_state_cache_calls_remove_service(self) -> None:
        """Entity found via state-cache attribute also calls the component service."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        servent_id = "some_app-cache_only"
        # Not in registry.
        mock_hass.registry.all_entities.return_value = []
        # But in state cache.
        mock_hass.get_entity_id_by_attribute.return_value = ["sensor.some_app_cache_only"]
        mock_hass.services.servents.remove_entity = AsyncMock(return_value=None)

        await plugin.remove_entity(servent_id)

        mock_hass.services.servents.remove_entity.assert_awaited_once_with(servent_id=servent_id)

    @pytest.mark.asyncio
    async def test_hass_not_enabled_raises_hass_error(self) -> None:
        """When HA is not configured, remove_entity raises DomovoyHassNotEnabledError."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        from domovoy.core.errors import DomovoyHassNotEnabledError

        mock_hass.registry.all_entities.side_effect = DomovoyHassNotEnabledError()

        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.remove_entity("any-id")
