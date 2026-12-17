"""Tests for rich device information from the calendar-versioned data model."""

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from serde import to_dict
from servents.data_model.entity_configs import DeviceConfig

from domovoy.core.app_infra import AppStatus
from domovoy.core.utils import strip_none_and_enums_from_containers
from domovoy.plugins.servents import ExtraConfig, ServentsPlugin

RICH_FIELDS = ("suggested_area", "configuration_url", "sw_version", "hw_version", "serial_number")


def _make_servents_plugin() -> tuple[ServentsPlugin, MagicMock, MagicMock, MagicMock]:
    """Create a ServentsPlugin with mocked dependencies for testing."""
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

    # Inject mocked plugins via name-mangled attributes.
    plugin_for_test = cast("Any", plugin)
    plugin_for_test._ServentsPlugin__hass = mock_hass
    plugin_for_test._ServentsPlugin__callbacks = mock_callbacks
    plugin_for_test._ServentsPlugin__meta = mock_meta

    # Set up default device
    plugin.post_prepare()

    return plugin, mock_hass, mock_callbacks, mock_meta


class TestDeviceConfig:
    """Dataclass-level tests for native rich device information."""

    def test_data_model_has_rich_fields(self) -> None:
        for field_name in RICH_FIELDS:
            assert field_name in DeviceConfig.__dataclass_fields__

    def test_accepts_and_stores_all_rich_fields(self) -> None:
        device = DeviceConfig(
            device_id="bedroom_climate",
            name="Bedroom Climate",
            manufacturer="Domovoy",
            model="Climate Controller",
            suggested_area="Bedroom",
            configuration_url="http://domovoy.local:8081/graphql",
            sw_version="1.2.3",
            hw_version="2.0",
            serial_number="SN-12345",
        )

        assert device.suggested_area == "Bedroom"
        assert device.configuration_url == "http://domovoy.local:8081/graphql"
        assert device.sw_version == "1.2.3"
        assert device.hw_version == "2.0"
        assert device.serial_number == "SN-12345"

    def test_rich_fields_default_to_none(self) -> None:
        device = DeviceConfig(device_id="minimal", name="Minimal")

        for field_name in RICH_FIELDS:
            assert getattr(device, field_name) is None


class TestDevicePayloadGolden:
    """Payload golden tests: what strip_none(to_dict(...)) puts on the wire."""

    def test_rich_fields_absent_from_payload_when_unset(self) -> None:
        device = DeviceConfig(device_id="minimal", name="Minimal")

        payload = strip_none_and_enums_from_containers(to_dict(device))

        assert payload == {"device_id": "minimal", "name": "Minimal", "is_global": False}

    def test_rich_fields_present_in_payload_when_set(self) -> None:
        device = DeviceConfig(
            device_id="bedroom",
            name="Bedroom Climate",
            suggested_area="Bedroom",
            configuration_url="http://domovoy.local:8081",
            sw_version="1.0",
            hw_version="2.0",
            serial_number="BED-001",
        )

        payload = strip_none_and_enums_from_containers(to_dict(device))

        assert payload == {
            "device_id": "bedroom",
            "name": "Bedroom Climate",
            "is_global": False,
            "suggested_area": "Bedroom",
            "configuration_url": "http://domovoy.local:8081",
            "sw_version": "1.0",
            "hw_version": "2.0",
            "serial_number": "BED-001",
        }

    def test_partial_rich_fields_only_set_keys_on_wire(self) -> None:
        device = DeviceConfig(
            device_id="garage",
            name="Garage",
            suggested_area="Garage",
        )

        payload = strip_none_and_enums_from_containers(to_dict(device))

        assert payload["suggested_area"] == "Garage"
        assert "configuration_url" not in payload
        assert "sw_version" not in payload
        assert "hw_version" not in payload
        assert "serial_number" not in payload


class TestServentDeviceInfoWire:
    """End-to-end plugin tests: rich fields on the create_entity service call."""

    def test_set_default_device_with_rich_fields(self) -> None:
        """set_default_device_for_app accepts and preserves rich device fields."""
        plugin, _, _, _ = _make_servents_plugin()

        device = DeviceConfig(
            device_id="office_climate",
            name="Office Climate",
            suggested_area="Office",
            configuration_url="http://domovoy.local:8081/graphql",
            sw_version="2.0",
            hw_version="1.5",
            serial_number="ABC-789",
        )

        plugin.set_default_device_for_app(device)
        retrieved = plugin.get_default_device_for_app()

        assert retrieved is device
        assert isinstance(retrieved, DeviceConfig)
        assert retrieved.suggested_area == "Office"

    @pytest.mark.asyncio
    async def test_create_entity_sends_rich_fields_in_device_definition(self) -> None:
        """Rich fields on the app default device reach the service-call payload."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        plugin.set_default_device_for_app(
            DeviceConfig(
                device_id="living_room_lights",
                name="Living Room",
                suggested_area="Living Room",
                configuration_url="http://domovoy.local:8081",
                sw_version="3.0",
                hw_version="4.0",
                serial_number="LR-001",
            ),
        )

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute = MagicMock(return_value=["sensor.brightness"])

        await plugin.create_sensor(servent_id="brightness", name="Brightness")

        call_kwargs = mock_hass.services.servents.create_entity.call_args[1]
        entities = call_kwargs["entities"]
        assert len(entities) == 1

        device_def = entities[0]["device_definition"]
        assert device_def["device_id"] == "living_room_lights"
        assert device_def["suggested_area"] == "Living Room"
        assert device_def["configuration_url"] == "http://domovoy.local:8081"
        assert device_def["sw_version"] == "3.0"
        assert device_def["hw_version"] == "4.0"
        assert device_def["serial_number"] == "LR-001"

    @pytest.mark.asyncio
    async def test_create_entity_per_entity_device_config_sends_rich_fields(self) -> None:
        """Rich fields via ExtraConfig(device_config=...) reach the payload."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        custom_device = DeviceConfig(
            device_id="custom_device_id",
            name="Custom Device",
            suggested_area="Garage",
            configuration_url="http://custom.local",
            hw_version="v1",
        )

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute = MagicMock(return_value=["sensor.test"])

        await plugin.create_sensor(
            servent_id="test_sensor",
            name="Test Sensor",
            creation_config=ExtraConfig(device_config=custom_device),
        )

        call_kwargs = mock_hass.services.servents.create_entity.call_args[1]
        device_def = call_kwargs["entities"][0]["device_definition"]

        assert device_def["device_id"] == "custom_device_id"
        assert device_def["name"] == "Custom Device"
        assert device_def["suggested_area"] == "Garage"
        assert device_def["configuration_url"] == "http://custom.local"
        assert device_def["hw_version"] == "v1"
        assert "sw_version" not in device_def
        assert "serial_number" not in device_def

    @pytest.mark.asyncio
    async def test_create_entity_default_device_omits_unset_rich_fields(self) -> None:
        """The default DeviceConfig omits unset rich fields from the payload."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute = MagicMock(return_value=["sensor.test"])

        await plugin.create_sensor(servent_id="plain_sensor", name="Plain Sensor")

        call_kwargs = mock_hass.services.servents.create_entity.call_args[1]
        device_def = call_kwargs["entities"][0]["device_definition"]

        for field_name in RICH_FIELDS:
            assert field_name not in device_def
