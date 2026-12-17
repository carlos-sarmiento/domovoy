"""Tests for Event entities (create_event / ServEntEvent).

Covers:
- EventConfig construction and validation (event_types non-empty, no blanks)
- EventEntityType wire value is "event"
- create_event config wiring (event_types, device_class, entity_type passed to service)
- ServEntEvent.trigger() validates event_type against allowed list (ValueError on mismatch)
- ServEntEvent.trigger() calls servents.trigger_event with correct payload
- ServEntEvent.set_to() raises NotImplementedError
- ServEntEvent.get_state() returns str | None (timestamp string or None for unknown)
- inventory registration via _register_entity
- availability inheritance from ServEntEntity base (set_unavailable/set_available)
"""

# ruff: noqa: FBT001, FBT002

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.app_infra import AppStatus
from domovoy.plugins.servents import ServentsPlugin
from domovoy.plugins.servents.entities import ServEntEvent
from domovoy.plugins.servents.event import EventConfig, EventEntityType

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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

    plugin_for_test = cast("Any", plugin)
    plugin_for_test._ServentsPlugin__hass = mock_hass
    plugin_for_test._ServentsPlugin__callbacks = mock_callbacks
    plugin_for_test._ServentsPlugin__meta = mock_meta

    plugin.post_prepare()

    return plugin, mock_hass, mock_callbacks, mock_meta


# ---------------------------------------------------------------------------
# EventEntityType
# ---------------------------------------------------------------------------


class TestEventEntityType:
    def test_event_entity_type_wire_value(self) -> None:
        assert EventEntityType.EVENT == "event"

    def test_event_entity_type_is_str(self) -> None:
        assert isinstance(EventEntityType.EVENT, str)


# ---------------------------------------------------------------------------
# EventConfig validation
# ---------------------------------------------------------------------------


class TestEventConfig:
    def test_basic_config_creation(self) -> None:
        cfg = EventConfig(servent_id="doorbell", name="Doorbell", event_types=["pressed", "held"])
        assert str(cfg.entity_type) == "event"
        assert cfg.event_types == ["pressed", "held"]
        assert cfg.device_class is None

    def test_config_with_device_class(self) -> None:
        cfg = EventConfig(
            servent_id="doorbell",
            name="Doorbell",
            event_types=["pressed"],
            device_class="doorbell",
        )
        assert cfg.device_class == "doorbell"

    def test_empty_event_types_raises(self) -> None:
        with pytest.raises(ValueError, match="non-empty list"):
            EventConfig(servent_id="x", name="X", event_types=[])

    def test_event_types_with_blank_string_raises(self) -> None:
        with pytest.raises(ValueError, match="non-empty strings"):
            EventConfig(servent_id="x", name="X", event_types=["pressed", ""])

    def test_event_types_with_whitespace_only_raises(self) -> None:
        with pytest.raises(ValueError, match="non-empty strings"):
            EventConfig(servent_id="x", name="X", event_types=["  "])

    def test_single_event_type_is_valid(self) -> None:
        cfg = EventConfig(servent_id="x", name="X", event_types=["pressed"])
        assert cfg.event_types == ["pressed"]

    def test_entity_type_is_forced_to_event_string(self) -> None:
        cfg = EventConfig(servent_id="x", name="X", event_types=["a"])
        assert str(cfg.entity_type) == "event"
        assert cfg.entity_type == EventEntityType.EVENT


# ---------------------------------------------------------------------------
# create_event config wiring
# ---------------------------------------------------------------------------


class TestCreateEventConfigWiring:
    async def test_create_event_calls_create_entity(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["event.test_app_doorbell"]

        entity = await plugin.create_event(
            servent_id="doorbell",
            name="Doorbell",
            event_types=["pressed", "held"],
        )

        mock_hass.services.servents.create_entity.assert_called_once()
        assert isinstance(entity, ServEntEvent)

    async def test_create_event_returns_servent_event(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["event.test_app_doorbell"]

        entity = await plugin.create_event(
            servent_id="doorbell",
            name="Doorbell",
            event_types=["pressed"],
        )

        assert isinstance(entity, ServEntEvent)

    async def test_create_event_config_fields_passed_to_service(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["event.test_app_doorbell"]

        await plugin.create_event(
            servent_id="doorbell",
            name="Doorbell",
            event_types=["pressed", "held"],
            device_class="doorbell",
        )

        call_args = mock_hass.services.servents.create_entity.call_args
        entities_list: list[dict[str, Any]] = call_args.kwargs["entities"]
        assert len(entities_list) == 1
        cfg_dict = entities_list[0]

        assert cfg_dict["entity_type"] == "event"
        assert cfg_dict["name"] == "Doorbell"
        assert cfg_dict["event_types"] == ["pressed", "held"]
        assert cfg_dict["device_class"] == "doorbell"

    async def test_create_event_entity_type_wire_value(self) -> None:
        """entity_type sent to the component must be the string 'event'."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["event.test_app_bell"]

        await plugin.create_event(
            servent_id="bell",
            name="Bell",
            event_types=["ring"],
        )

        call_args = mock_hass.services.servents.create_entity.call_args
        entities_list: list[dict[str, Any]] = call_args.kwargs["entities"]
        assert entities_list[0]["entity_type"] == "event"

    async def test_create_event_empty_event_types_raises_before_service_call(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()

        with pytest.raises(ValueError, match="non-empty list"):
            await plugin.create_event(
                servent_id="bell",
                name="Bell",
                event_types=[],
            )

        mock_hass.services.servents.create_entity.assert_not_called()

    async def test_create_event_registers_in_inventory(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["event.test_app_doorbell"]

        await plugin.create_event(
            servent_id="doorbell",
            name="Doorbell",
            event_types=["pressed"],
        )

        entities = plugin.list_entities()
        assert len(entities) == 1
        entry = entities[0]
        assert entry["servent_id"] == "test_app-doorbell"
        assert entry["name"] == "Doorbell"
        assert entry["entity_type"] == "event"

    async def test_create_event_device_class_none_not_sent(self) -> None:
        """None device_class should be stripped from the wire payload."""
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["event.test_app_bell"]

        await plugin.create_event(
            servent_id="bell",
            name="Bell",
            event_types=["ring"],
            # No device_class
        )

        call_args = mock_hass.services.servents.create_entity.call_args
        cfg_dict = call_args.kwargs["entities"][0]
        # strip_none_and_enums_from_containers removes None values
        assert "device_class" not in cfg_dict


# ---------------------------------------------------------------------------
# ServEntEvent.trigger() — valid and invalid event types
# ---------------------------------------------------------------------------


class TestServEntEventTrigger:
    def _make_event_entity(
        self,
        mock_hass: MagicMock,
        servent_id: str = "test_app-doorbell",
        event_types: list[str] | None = None,
    ) -> ServEntEvent:
        config = EventConfig(
            servent_id=servent_id,
            name="Doorbell",
            event_types=event_types or ["pressed", "held"],
        )
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntEvent(mock_hass, servent_id, config, device_config)

    async def test_trigger_valid_event_type_calls_service(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.trigger_event = AsyncMock()
        entity = self._make_event_entity(mock_hass)

        await entity.trigger("pressed")

        mock_hass.services.servents.trigger_event.assert_called_once()
        call_kwargs = mock_hass.services.servents.trigger_event.call_args.kwargs
        assert call_kwargs["servent_id"] == "test_app-doorbell"
        assert call_kwargs["event_type"] == "pressed"
        assert call_kwargs["attributes"] == {}

    async def test_trigger_with_attributes(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.trigger_event = AsyncMock()
        entity = self._make_event_entity(mock_hass)

        await entity.trigger("pressed", attributes={"confidence": 0.93})

        call_kwargs = mock_hass.services.servents.trigger_event.call_args.kwargs
        assert call_kwargs["attributes"] == {"confidence": 0.93}

    async def test_trigger_invalid_event_type_raises_value_error(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.trigger_event = AsyncMock()
        entity = self._make_event_entity(mock_hass)

        with pytest.raises(ValueError, match="not in the allowed list"):
            await entity.trigger("unknown_event")

    async def test_trigger_invalid_type_does_not_call_service(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.trigger_event = AsyncMock()
        entity = self._make_event_entity(mock_hass)

        with pytest.raises(ValueError):
            await entity.trigger("invalid")

        mock_hass.services.servents.trigger_event.assert_not_called()

    async def test_trigger_second_event_type_is_also_valid(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.trigger_event = AsyncMock()
        entity = self._make_event_entity(mock_hass, event_types=["pressed", "held"])

        await entity.trigger("held")

        call_kwargs = mock_hass.services.servents.trigger_event.call_args.kwargs
        assert call_kwargs["event_type"] == "held"

    async def test_trigger_empty_attributes_defaults_to_empty_dict(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.trigger_event = AsyncMock()
        entity = self._make_event_entity(mock_hass)

        await entity.trigger("pressed")

        call_kwargs = mock_hass.services.servents.trigger_event.call_args.kwargs
        assert call_kwargs["attributes"] == {}

    async def test_trigger_attributes_none_sends_empty_dict(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.trigger_event = AsyncMock()
        entity = self._make_event_entity(mock_hass)

        await entity.trigger("pressed", attributes=None)

        call_kwargs = mock_hass.services.servents.trigger_event.call_args.kwargs
        assert call_kwargs["attributes"] == {}

    async def test_set_to_raises_not_implemented(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_event_entity(mock_hass)

        with pytest.raises(NotImplementedError, match="trigger"):
            await entity.set_to("some_state")


# ---------------------------------------------------------------------------
# ServEntEvent.get_state() typed parsing
# ---------------------------------------------------------------------------


class TestServEntEventGetState:
    def _make_event_entity(self, mock_hass: MagicMock, servent_id: str = "test_app-doorbell") -> ServEntEvent:
        config = EventConfig(servent_id=servent_id, name="Doorbell", event_types=["pressed"])
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntEvent(mock_hass, servent_id, config, device_config)

    def test_get_state_returns_timestamp_string(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_event_entity(mock_hass)

        timestamp = "2026-07-03T10:15:30.000000+00:00"
        mock_hass.get_entity_id_by_attribute.return_value = ["event.test_app_doorbell"]
        mock_full_state = MagicMock()
        mock_full_state.state = timestamp
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result == timestamp
        assert isinstance(result, str)

    def test_get_state_returns_none_for_unknown(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_event_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["event.test_app_doorbell"]
        mock_full_state = MagicMock()
        mock_full_state.state = "unknown"
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result is None

    def test_get_state_returns_none_when_entity_not_found(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_event_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = []

        result = entity.get_state()
        assert result is None

    def test_get_state_returns_none_for_none_state(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_event_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["event.test_app_doorbell"]
        mock_full_state = MagicMock()
        mock_full_state.state = None
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result is None


# ---------------------------------------------------------------------------
# Inventory registration
# ---------------------------------------------------------------------------


class TestServEntEventInventory:
    async def test_event_entity_appears_in_list_entities(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["event.test_app_doorbell"]

        await plugin.create_event(
            servent_id="doorbell",
            name="Doorbell",
            event_types=["pressed"],
        )

        entities = plugin.list_entities()
        assert len(entities) == 1
        assert entities[0]["servent_id"] == "test_app-doorbell"
        assert entities[0]["name"] == "Doorbell"
        assert entities[0]["entity_type"] == "event"

    async def test_event_entity_in_get_owned_entities(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["event.test_app_doorbell"]

        entity = await plugin.create_event(
            servent_id="doorbell",
            name="Doorbell",
            event_types=["pressed"],
        )

        owned = plugin.get_owned_entities()
        assert entity in owned

    async def test_multiple_event_entities_tracked(self) -> None:
        plugin, mock_hass, _, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["event.test_app_x"]

        await plugin.create_event(servent_id="doorbell", name="Doorbell", event_types=["pressed"])
        await plugin.create_event(servent_id="washer", name="Washer Done", event_types=["finished"])

        entities = plugin.list_entities()
        assert len(entities) == 2
        servent_ids = {e["servent_id"] for e in entities}
        assert "test_app-doorbell" in servent_ids
        assert "test_app-washer" in servent_ids


# ---------------------------------------------------------------------------
# Availability inheritance
# ---------------------------------------------------------------------------


class TestServEntEventAvailability:
    def _make_entity(self, mock_hass: MagicMock) -> ServEntEvent:
        config = EventConfig(servent_id="test_app-doorbell", name="Doorbell", event_types=["pressed"])
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntEvent(mock_hass, "test_app-doorbell", config, device_config)

    async def test_set_unavailable_marks_entity_unavailable(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)

        await entity.set_unavailable()

        assert entity.is_unavailable()
        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs.get("available") is False

    async def test_set_available_clears_unavailable_flag(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)

        await entity.set_unavailable()
        await entity.set_available()

        assert not entity.is_unavailable()

    def test_auto_unavailable_defaults_to_true(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)
        assert entity.auto_unavailable is True

    async def test_auto_unavailable_set_by_creation_config(self) -> None:
        from domovoy.plugins.servents import ExtraConfig

        plugin, mock_hass, _, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["event.test_app_doorbell"]

        creation_config = ExtraConfig(auto_unavailable=False)
        entity = await plugin.create_event(
            servent_id="doorbell",
            name="Doorbell",
            event_types=["pressed"],
            creation_config=creation_config,
        )

        assert entity.auto_unavailable is False

    async def test_trigger_does_not_affect_availability_tracking(self) -> None:
        """trigger() goes through trigger_event, not update_state — should not flip _is_unavailable."""
        mock_hass = MagicMock()
        mock_hass.services.servents.trigger_event = AsyncMock()
        entity = self._make_entity(mock_hass)

        # set unavailable first
        mock_hass.services.servents.update_state = AsyncMock()
        await entity.set_unavailable()
        assert entity.is_unavailable()

        # trigger should NOT restore availability (no update_state call)
        await entity.trigger("pressed")

        # still unavailable because trigger goes through trigger_event, not update_state
        assert entity.is_unavailable()
        # trigger_event called, update_state NOT called again
        mock_hass.services.servents.update_state.assert_called_once()  # only from set_unavailable
