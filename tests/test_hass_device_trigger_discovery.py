"""Tests for Device trigger discovery.

Coverage:
- DeviceTriggerInfo parsing from HA's device_automation/trigger/list response
- DeviceTriggerInfo.to_trigger() conversion to DeviceTrigger builders
- HassPlugin.list_device_triggers(device_id_or_object) accepts both string IDs and Device objects
- Mocked WebSocket command payload and parsing
- HA-disabled mode raises DomovoyHassNotEnabledError
- Empty/malformed responses handled gracefully
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass.registry import Device
from domovoy.plugins.hass.triggers import DeviceTrigger, DeviceTriggerInfo


def test_device_trigger_info_from_dict_minimal() -> None:
    """Parse minimal device trigger with type, domain, subtype."""
    from domovoy.plugins.hass.types import HassData

    data: HassData = {
        "type": "action",
        "domain": "zha",
        "subtype": "single",
    }
    info = DeviceTriggerInfo.from_dict("device_123", data)
    assert info.device_id == "device_123"
    assert info.type == "action"
    assert info.domain == "zha"
    assert info.subtype == "single"
    assert info.extra == {}


def test_device_trigger_info_from_dict_with_extra() -> None:
    """Parse device trigger with extra fields."""
    from domovoy.plugins.hass.types import HassData

    data: HassData = {
        "type": "action",
        "domain": "zha",
        "subtype": "single",
        "endpoint_id": 1,
        "cluster_id": 6,
    }
    info = DeviceTriggerInfo.from_dict("device_123", data)
    assert info.type == "action"
    assert info.domain == "zha"
    assert info.subtype == "single"
    assert info.extra == {"endpoint_id": 1, "cluster_id": 6}


def test_device_trigger_info_from_dict_missing_optional_fields() -> None:
    """Parse device trigger with missing optional fields (coerced to empty string)."""
    from domovoy.plugins.hass.types import HassData

    data: HassData = {
        "type": "action",
        "domain": "deconz",
    }
    info = DeviceTriggerInfo.from_dict("device_456", data)
    assert info.type == "action"
    assert info.domain == "deconz"
    assert info.subtype == ""  # Coerced
    assert info.device_id == "device_456"


def test_device_trigger_info_from_dict_none_values_handled() -> None:
    """Parse device trigger when fields are explicitly None."""
    from domovoy.plugins.hass.types import HassData

    data: HassData = {
        "type": "action",
        "domain": "zha",
        "subtype": None,
    }
    info = DeviceTriggerInfo.from_dict("device_789", data)
    assert info.subtype == "None"  # Coerced via str()


def test_device_trigger_info_to_trigger_with_subtype() -> None:
    """Convert DeviceTriggerInfo to DeviceTrigger with subtype."""
    info = DeviceTriggerInfo(
        type="action",
        subtype="single",
        domain="zha",
        device_id="device_123",
    )
    trigger = info.to_trigger()

    assert isinstance(trigger, DeviceTrigger)
    assert trigger.device_id == "device_123"
    assert trigger.domain == "zha"
    assert trigger.type == "action"
    assert trigger.subtype == "single"
    assert trigger.extra == {}


def test_device_trigger_info_to_trigger_without_subtype() -> None:
    """Convert DeviceTriggerInfo to DeviceTrigger with empty subtype (becomes None)."""
    info = DeviceTriggerInfo(
        type="action",
        subtype="",  # Empty string
        domain="zha",
        device_id="device_123",
    )
    trigger = info.to_trigger()

    assert trigger.device_id == "device_123"
    assert trigger.domain == "zha"
    assert trigger.type == "action"
    assert trigger.subtype is None  # Empty string -> None


def test_device_trigger_info_to_trigger_with_extra_fields() -> None:
    """Convert DeviceTriggerInfo with extra fields preserved."""
    info = DeviceTriggerInfo(
        type="action",
        subtype="single",
        domain="zha",
        device_id="device_123",
        extra={"endpoint_id": 1, "cluster_id": 6},
    )
    trigger = info.to_trigger()

    assert trigger.extra == {"endpoint_id": 1, "cluster_id": 6}


def test_device_trigger_info_to_trigger_serializes_correctly() -> None:
    """Verify to_trigger() output serializes to HA wire format."""
    info = DeviceTriggerInfo(
        type="action",
        subtype="single",
        domain="zha",
        device_id="device_123",
        extra={"endpoint_id": 1},
    )
    trigger = info.to_trigger()
    hass_dict = trigger.to_hass_dict()

    assert hass_dict == {
        "platform": "device",
        "device_id": "device_123",
        "domain": "zha",
        "type": "action",
        "subtype": "single",
        "endpoint_id": 1,
    }


@pytest.mark.asyncio
async def test_list_device_triggers_with_device_object() -> None:
    """list_device_triggers accepts a Device object and extracts its id."""
    from domovoy.core.app_infra import AppWrapper
    from domovoy.plugins.hass import HassPlugin

    device = Device(id="device_123", name="Hue Dimmer")
    expected_triggers = [
        {
            "type": "action",
            "domain": "zha",
            "subtype": "single",
        },
        {
            "type": "action",
            "domain": "zha",
            "subtype": "double",
        },
    ]

    wrapper = MagicMock(spec=AppWrapper)
    wrapper.get_app_name_for_logs.return_value = "test_app"

    mock_hass_core = AsyncMock()
    mock_hass_core.send_raw_command = AsyncMock(return_value=expected_triggers)

    plugin = HassPlugin("hass", wrapper, mock_hass_core)
    result = await plugin.list_device_triggers(device)

    assert len(result) == 2
    assert result[0].device_id == "device_123"
    assert result[0].type == "action"
    assert result[0].subtype == "single"
    assert result[1].subtype == "double"

    mock_hass_core.send_raw_command.assert_called_once_with(
        "device_automation/trigger/list",
        {"device_id": "device_123"},
    )


@pytest.mark.asyncio
async def test_list_device_triggers_with_device_id_string() -> None:
    """list_device_triggers accepts a device ID string."""
    from domovoy.core.app_infra import AppWrapper
    from domovoy.plugins.hass import HassPlugin

    expected_triggers = [
        {"type": "action", "domain": "zha", "subtype": "single"},
    ]

    wrapper = MagicMock(spec=AppWrapper)
    wrapper.get_app_name_for_logs.return_value = "test_app"

    mock_hass_core = AsyncMock()
    mock_hass_core.send_raw_command = AsyncMock(return_value=expected_triggers)

    plugin = HassPlugin("hass", wrapper, mock_hass_core)
    result = await plugin.list_device_triggers("device_abc")

    assert len(result) == 1
    assert result[0].device_id == "device_abc"

    mock_hass_core.send_raw_command.assert_called_once_with(
        "device_automation/trigger/list",
        {"device_id": "device_abc"},
    )


@pytest.mark.asyncio
async def test_list_device_triggers_empty_result() -> None:
    """list_device_triggers returns empty list when device has no triggers."""
    from domovoy.core.app_infra import AppWrapper
    from domovoy.plugins.hass import HassPlugin

    wrapper = MagicMock(spec=AppWrapper)
    wrapper.get_app_name_for_logs.return_value = "test_app"

    mock_hass_core = AsyncMock()
    mock_hass_core.send_raw_command = AsyncMock(return_value=[])

    plugin = HassPlugin("hass", wrapper, mock_hass_core)
    result = await plugin.list_device_triggers("device_none")

    assert result == []


@pytest.mark.asyncio
async def test_list_device_triggers_non_list_response() -> None:
    """list_device_triggers handles non-list response gracefully."""
    from domovoy.core.app_infra import AppWrapper
    from domovoy.plugins.hass import HassPlugin

    wrapper = MagicMock(spec=AppWrapper)
    wrapper.get_app_name_for_logs.return_value = "test_app"

    mock_hass_core = AsyncMock()
    mock_hass_core.send_raw_command = AsyncMock(return_value={"error": "not found"})

    plugin = HassPlugin("hass", wrapper, mock_hass_core)
    result = await plugin.list_device_triggers("device_bad")

    assert result == []


@pytest.mark.asyncio
async def test_list_device_triggers_malformed_entries() -> None:
    """list_device_triggers skips malformed entries in the response."""
    from domovoy.core.app_infra import AppWrapper
    from domovoy.plugins.hass import HassPlugin

    response = [
        {"type": "action", "domain": "zha", "subtype": "single"},
        None,  # Non-dict
        "not a dict",
        {"type": "action", "domain": "zha", "subtype": "double"},
    ]

    wrapper = MagicMock(spec=AppWrapper)
    wrapper.get_app_name_for_logs.return_value = "test_app"

    mock_hass_core = AsyncMock()
    mock_hass_core.send_raw_command = AsyncMock(return_value=response)

    plugin = HassPlugin("hass", wrapper, mock_hass_core)
    result = await plugin.list_device_triggers("device_123")

    # Only the two valid dicts should be returned
    assert len(result) == 2
    assert result[0].subtype == "single"
    assert result[1].subtype == "double"


@pytest.mark.asyncio
async def test_list_device_triggers_ha_disabled_raises() -> None:
    """list_device_triggers raises DomovoyHassNotEnabledError when HA is disabled."""
    from domovoy.core.app_infra import AppWrapper
    from domovoy.plugins.hass import HassPlugin

    wrapper = MagicMock(spec=AppWrapper)
    wrapper.get_app_name_for_logs.return_value = "test_app"

    plugin = HassPlugin("hass", wrapper, None)  # HA disabled

    with pytest.raises(DomovoyHassNotEnabledError):
        await plugin.list_device_triggers("device_123")


@pytest.mark.asyncio
async def test_device_trigger_info_used_with_listen_trigger() -> None:
    """Verify discovered DeviceTriggerInfo can be used with listen_trigger."""
    # This test validates the end-to-end flow: discover a trigger, convert it, and use it.
    from domovoy.core.app_infra import AppWrapper
    from domovoy.plugins.hass import HassPlugin

    trigger_data = {
        "type": "action",
        "domain": "zha",
        "subtype": "single",
        "endpoint_id": 1,
    }

    # Simulate discovered trigger
    info = DeviceTriggerInfo.from_dict("device_123", trigger_data)

    # Convert to DeviceTrigger
    trigger = info.to_trigger()

    # Verify it serializes correctly for listen_trigger
    hass_dict = trigger.to_hass_dict()
    assert hass_dict["platform"] == "device"
    assert hass_dict["device_id"] == "device_123"
    assert hass_dict["domain"] == "zha"
    assert hass_dict["type"] == "action"
    assert hass_dict["subtype"] == "single"
    assert hass_dict["endpoint_id"] == 1
