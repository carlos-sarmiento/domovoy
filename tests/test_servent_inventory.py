"""Tests for Entity inventory tracking."""

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.app_infra import AppStatus
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
from domovoy.plugins.hass.registry import EntityRegistryEntry
from domovoy.plugins.servents import ServentsPlugin
from domovoy.plugins.servents.entities import ServEntSensor, ServEntSwitch


def _make_servents_plugin() -> tuple[ServentsPlugin, MagicMock, MagicMock, MagicMock]:
    """Create a ServentsPlugin with mocked dependencies for testing."""
    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()
    wrapper.status = AppStatus.RUNNING

    plugin = ServentsPlugin("servents_v2", wrapper)

    mock_hass = MagicMock()
    mock_hass.get_entity_id_by_attribute.return_value = []
    mock_hass.registry.all_entities.return_value = []
    mock_callbacks = MagicMock()
    mock_meta = MagicMock()
    mock_meta.get_app_name.return_value = "test_app"
    mock_meta.get_module_name.return_value = "test_module"
    mock_meta.get_class_name.return_value = "TestClass"

    # Inject mocked plugins via name-mangled attributes.
    plugin_for_test = cast("Any", plugin)
    plugin_for_test._ServentsPlugin__hass = mock_hass
    plugin_for_test._ServentsPlugin__callbacks = mock_callbacks
    plugin_for_test._ServentsPlugin__meta = mock_meta

    # Set up default device
    plugin.post_prepare()

    return plugin, mock_hass, mock_callbacks, mock_meta


class TestServentInventory:
    """Tests for entity inventory tracking."""

    def test_list_entities_empty(self) -> None:
        """Entity inventory for an app with no entities should be empty."""
        plugin, _, _, _ = _make_servents_plugin()

        entities = plugin.list_entities()
        assert entities == []

    def test_list_entities_register_single_sensor(self) -> None:
        """list_entities should track a single sensor creation."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        # Create a sensor entity
        entity_config = MagicMock()
        entity_config.servent_id = "test_app-test_sensor"
        entity_config.name = "Test Sensor"
        device_config = MagicMock()
        device_config.device_id = "test_app"

        sensor = ServEntSensor(mock_hass, "test_app-test_sensor", entity_config, device_config)
        plugin._register_entity(sensor)

        entities = plugin.list_entities()
        assert len(entities) == 1

        entity_data = entities[0]
        assert entity_data["servent_id"] == "test_app-test_sensor"
        assert entity_data["name"] == "Test Sensor"
        assert entity_data["device_id"] == "test_app"
        assert entity_data["is_registered"] is False
        assert entity_data["registration_status"] == "missing"

    def test_list_entities_register_multiple(self) -> None:
        """list_entities should track multiple entity creations."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        # Create a sensor
        sensor_config = MagicMock()
        sensor_config.servent_id = "test_app-sensor1"
        sensor_config.name = "Sensor 1"
        device_config = MagicMock()
        device_config.device_id = "test_app"

        sensor = ServEntSensor(mock_hass, "test_app-sensor1", sensor_config, device_config)
        plugin._register_entity(sensor)

        # Create a switch
        switch_config = MagicMock()
        switch_config.servent_id = "test_app-switch1"
        switch_config.name = "Switch 1"

        switch = ServEntSwitch(mock_hass, "test_app-switch1", switch_config, device_config)
        plugin._register_entity(switch)

        entities = plugin.list_entities()
        assert len(entities) == 2

        servent_ids = {e["servent_id"] for e in entities}
        assert "test_app-sensor1" in servent_ids
        assert "test_app-switch1" in servent_ids

    def test_list_entities_reports_live_registered_entity(self) -> None:
        """A matching HA registry entry and live state are reported as registered."""
        plugin, mock_hass, _, _ = _make_servents_plugin()
        servent_id = "test_app-test_sensor"
        entity_id = get_type_instance_for_entity_id("sensor.test_app_test_sensor")
        mock_hass.get_entity_id_by_attribute.return_value = [entity_id]
        mock_hass.registry.all_entities.return_value = [
            EntityRegistryEntry(
                entity_id=entity_id,
                platform="servents",
                unique_id=f"sensor-{servent_id}",
            ),
        ]

        entity_config = MagicMock(servent_id=servent_id, name="Test Sensor")
        device_config = MagicMock(device_id="test_app")
        plugin._register_entity(ServEntSensor(mock_hass, servent_id, entity_config, device_config))

        entity_data = plugin.list_entities()[0]

        assert entity_data["entity_id"] == "sensor.test_app_test_sensor"
        assert entity_data["is_registered"] is True
        assert entity_data["is_disabled"] is False
        assert entity_data["registration_status"] == "registered"

    def test_list_entities_reports_disabled_registry_entity(self) -> None:
        """Disabled HA entities remain registered even though they have no live state."""
        plugin, mock_hass, _, _ = _make_servents_plugin()
        servent_id = "test_app-disabled_sensor"
        entity_id = get_type_instance_for_entity_id("sensor.test_app_disabled_sensor")
        mock_hass.registry.all_entities.return_value = [
            EntityRegistryEntry(
                entity_id=entity_id,
                platform="servents",
                unique_id=f"sensor-{servent_id}",
                disabled_by="user",
            ),
        ]

        entity_config = MagicMock(servent_id=servent_id, name="Disabled Sensor")
        device_config = MagicMock(device_id="test_app")
        plugin._register_entity(ServEntSensor(mock_hass, servent_id, entity_config, device_config))

        entity_data = plugin.list_entities()[0]

        assert entity_data["entity_id"] == "sensor.test_app_disabled_sensor"
        assert entity_data["is_registered"] is True
        assert entity_data["is_disabled"] is True
        assert entity_data["registration_status"] == "disabled"
