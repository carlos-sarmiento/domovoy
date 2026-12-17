"""GraphQL entity cache inspection via entities/entity queries.

Tests the resolver + type mapping for entity state inspection.
"""

from __future__ import annotations

import datetime
import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytz
import strawberry

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.logging.ring_buffer_handler import LogEntry
from domovoy.core.services.webapi.schema import build_schema


class _FakeConfig:
    timezone = "UTC"

    def __init__(self) -> None:
        pass

    def get_timezone(self) -> Any:
        return pytz.timezone(self.timezone)

    def get_astral_location(self) -> None:
        return None


def _no_logs(**_: Any) -> list[LogEntry]:
    return []


class _FakeEntityState:
    """Mock entity state from HassCore."""

    def __init__(
        self,
        entity_id: str,
        state: str,
        attributes: dict[str, Any],
        last_changed: datetime.datetime | None = None,
        last_updated: datetime.datetime | None = None,
    ) -> None:
        self.entity_id = _FakeEntityId(entity_id)
        self.state = state
        self.attributes = attributes
        self.last_changed = last_changed or datetime.datetime.now(tz=pytz.UTC)
        self.last_updated = last_updated or datetime.datetime.now(tz=pytz.UTC)

    def __str__(self) -> str:
        return self.entity_id.to_string()


class _FakeEntityId:
    """Mock EntityID that can be converted to string."""

    def __init__(self, entity_id: str) -> None:
        self._entity_id = entity_id

    def to_string(self) -> str:
        return self._entity_id

    def __str__(self) -> str:
        return self._entity_id


async def test_graphql_entity_single_when_hass_disabled() -> None:
    """Entity query returns None when HA is not configured."""

    async def get_apps() -> dict[str, AppWrapper]:
        return {}

    schema = build_schema(
        get_all_apps_by_name=get_apps,
        get_log_entries=_no_logs,
        request_shutdown=None,
        hass_core=None,
    )

    query = """
    query {
      entity(entityId: "light.living_room") {
        entityId
        state
      }
    }
    """
    result = await schema.execute(query)
    assert result.errors is None, result.errors
    assert result.data is not None
    assert result.data["entity"] is None  # type: ignore


async def test_graphql_entity_single_not_found() -> None:
    """Entity query returns None when entity not in cache."""
    hass_core = MagicMock()
    hass_core.get_state.return_value = None
    hass_core.get_all_entities.return_value = []

    async def get_apps() -> dict[str, AppWrapper]:
        return {}

    with patch("domovoy.plugins.hass.domains.get_type_instance_for_entity_id") as mock_get_type:
        mock_get_type.return_value = "light.living_room"
        schema = build_schema(
            get_all_apps_by_name=get_apps,
            get_log_entries=_no_logs,
            request_shutdown=None,
            hass_core=hass_core,
        )

        query = """
        query {
          entity(entityId: "light.living_room") {
            entityId
            state
          }
        }
        """
        result = await schema.execute(query)
        assert result.errors is None, result.errors
        assert result.data is not None
        assert result.data["entity"] is None


async def test_graphql_entity_single_found() -> None:
    """Entity query returns entity with state, attributes, and timestamps."""
    now = datetime.datetime.now(tz=pytz.UTC)
    entity_state = _FakeEntityState(
        entity_id="light.living_room",
        state="on",
        attributes={"brightness": 255, "color_temp": 250},
        last_changed=now - datetime.timedelta(minutes=5),
        last_updated=now,
    )

    hass_core = MagicMock()
    hass_core.get_state.return_value = entity_state

    async def get_apps() -> dict[str, AppWrapper]:
        return {}

    with patch("domovoy.plugins.hass.domains.get_type_instance_for_entity_id") as mock_get_type:
        mock_get_type.return_value = "light.living_room"
        schema = build_schema(
            get_all_apps_by_name=get_apps,
            get_log_entries=_no_logs,
            request_shutdown=None,
            hass_core=hass_core,
        )

        query = """
        query {
          entity(entityId: "light.living_room") {
            entityId
            state
            attributes
            lastChanged
            lastUpdated
          }
        }
        """
        result = await schema.execute(query)
        assert result.errors is None, result.errors
        assert result.data is not None

        entity = result.data["entity"]
        assert entity is not None
        assert entity["entityId"] == "light.living_room"
        assert entity["state"] == "on"

        # Attributes should be a JSON string
        attrs = json.loads(entity["attributes"])
        assert attrs["brightness"] == 255
        assert attrs["color_temp"] == 250

        # Timestamps should be ISO format
        assert entity["lastChanged"] is not None
        assert entity["lastUpdated"] is not None


async def test_graphql_entities_empty_when_hass_disabled() -> None:
    """Entities query returns empty list when HA is not configured."""

    async def get_apps() -> dict[str, AppWrapper]:
        return {}

    schema = build_schema(
        get_all_apps_by_name=get_apps,
        get_log_entries=_no_logs,
        request_shutdown=None,
        hass_core=None,
    )

    query = """
    query {
      entities {
        count
        nodes {
          entityId
          state
        }
      }
    }
    """
    result = await schema.execute(query)
    assert result.errors is None, result.errors
    assert result.data is not None
    assert result.data["entities"]["count"] == 0
    assert result.data["entities"]["nodes"] == []


async def test_graphql_entities_all() -> None:
    """Entities query returns all entities when no filters."""
    entity1 = _FakeEntityState("light.living_room", "on", {"brightness": 255})
    entity2 = _FakeEntityState("switch.kitchen", "off", {})
    entity3 = _FakeEntityState("sensor.temperature", "21.5", {"unit_of_measurement": "°C"})

    hass_core = MagicMock()
    hass_core.get_all_entities.return_value = [entity1, entity2, entity3]

    async def get_apps() -> dict[str, AppWrapper]:
        return {}

    schema = build_schema(
        get_all_apps_by_name=get_apps,
        get_log_entries=_no_logs,
        request_shutdown=None,
        hass_core=hass_core,
    )

    query = """
    query {
      entities {
        count
        nodes {
          entityId
          state
        }
      }
    }
    """
    result = await schema.execute(query)
    assert result.errors is None, result.errors
    assert result.data is not None
    assert result.data["entities"]["count"] == 3

    nodes = result.data["entities"]["nodes"]
    assert len(nodes) == 3
    assert nodes[0]["entityId"] == "light.living_room"
    assert nodes[0]["state"] == "on"
    assert nodes[1]["entityId"] == "switch.kitchen"
    assert nodes[1]["state"] == "off"
    assert nodes[2]["entityId"] == "sensor.temperature"
    assert nodes[2]["state"] == "21.5"


async def test_graphql_entities_filter_by_id_substring() -> None:
    """Entities query filters by id_substring (case-insensitive)."""
    entity1 = _FakeEntityState("light.living_room", "on", {})
    entity2 = _FakeEntityState("light.bedroom", "off", {})
    entity3 = _FakeEntityState("switch.kitchen", "on", {})

    hass_core = MagicMock()
    hass_core.get_all_entities.return_value = [entity1, entity2, entity3]

    async def get_apps() -> dict[str, AppWrapper]:
        return {}

    schema = build_schema(
        get_all_apps_by_name=get_apps,
        get_log_entries=_no_logs,
        request_shutdown=None,
        hass_core=hass_core,
    )

    # Filter by "living"
    query = """
    query {
      entities(idSubstring: "living") {
        count
        nodes {
          entityId
        }
      }
    }
    """
    result = await schema.execute(query)
    assert result.errors is None, result.errors
    assert result.data is not None
    assert result.data["entities"]["count"] == 1
    assert result.data["entities"]["nodes"][0]["entityId"] == "light.living_room"  # type: ignore

    # Filter by "light" (should match multiple)
    query = """
    query {
      entities(idSubstring: "light") {
        count
        nodes {
          entityId
        }
      }
    }
    """
    result = await schema.execute(query)
    assert result.errors is None, result.errors
    assert result.data["entities"]["count"] == 2  # type: ignore

    # Case-insensitive match
    query = """
    query {
      entities(idSubstring: "KITCHEN") {
        count
        nodes {
          entityId
        }
      }
    }
    """
    result = await schema.execute(query)
    assert result.errors is None, result.errors
    assert result.data["entities"]["count"] == 1  # type: ignore
    assert result.data["entities"]["nodes"][0]["entityId"] == "switch.kitchen"  # type: ignore


async def test_graphql_entities_filter_by_domain() -> None:
    """Entities query filters by domain."""
    entity1 = _FakeEntityState("light.living_room", "on", {})
    entity2 = _FakeEntityState("light.bedroom", "off", {})
    entity3 = _FakeEntityState("switch.kitchen", "on", {})
    entity4 = _FakeEntityState("sensor.temperature", "21.5", {})

    hass_core = MagicMock()
    hass_core.get_all_entities.return_value = [entity1, entity2, entity3, entity4]

    async def get_apps() -> dict[str, AppWrapper]:
        return {}

    schema = build_schema(
        get_all_apps_by_name=get_apps,
        get_log_entries=_no_logs,
        request_shutdown=None,
        hass_core=hass_core,
    )

    # Filter by "light" domain
    query = """
    query {
      entities(domain: "light") {
        count
        nodes {
          entityId
        }
      }
    }
    """
    result = await schema.execute(query)
    assert result.errors is None, result.errors
    assert result.data is not None
    assert result.data["entities"]["count"] == 2
    node_ids = [n["entityId"] for n in result.data["entities"]["nodes"]]
    assert "light.living_room" in node_ids
    assert "light.bedroom" in node_ids

    # Filter by "switch" domain (case-insensitive)
    query = """
    query {
      entities(domain: "SWITCH") {
        count
        nodes {
          entityId
        }
      }
    }
    """
    result = await schema.execute(query)
    assert result.errors is None, result.errors
    assert result.data is not None
    assert result.data["entities"]["count"] == 1  # type: ignore
    assert result.data["entities"]["nodes"][0]["entityId"] == "switch.kitchen"  # type: ignore


async def test_graphql_entities_filter_combined() -> None:
    """Entities query with both id_substring and domain filters."""
    entity1 = _FakeEntityState("light.living_room", "on", {})
    entity2 = _FakeEntityState("light.bedroom", "off", {})
    entity3 = _FakeEntityState("switch.living_room", "on", {})

    hass_core = MagicMock()
    hass_core.get_all_entities.return_value = [entity1, entity2, entity3]

    async def get_apps() -> dict[str, AppWrapper]:
        return {}

    schema = build_schema(
        get_all_apps_by_name=get_apps,
        get_log_entries=_no_logs,
        request_shutdown=None,
        hass_core=hass_core,
    )

    # Filter by "living" substring and "light" domain
    query = """
    query {
      entities(idSubstring: "living", domain: "light") {
        count
        nodes {
          entityId
        }
      }
    }
    """
    result = await schema.execute(query)
    assert result.errors is None, result.errors
    assert result.data is not None
    assert result.data["entities"]["count"] == 1
    assert result.data["entities"]["nodes"][0]["entityId"] == "light.living_room"


async def test_graphql_entities_attributes_serialization() -> None:
    """Entities query correctly serializes attributes to JSON."""
    entity = _FakeEntityState(
        entity_id="sensor.humidity",
        state="65",
        attributes={
            "unit_of_measurement": "%",
            "device_class": "humidity",
            "friendly_name": "Bathroom Humidity",
            "nested": {"key": "value"},
            "list": [1, 2, 3],
        },
    )

    hass_core = MagicMock()
    hass_core.get_all_entities.return_value = [entity]

    async def get_apps() -> dict[str, AppWrapper]:
        return {}

    schema = build_schema(
        get_all_apps_by_name=get_apps,
        get_log_entries=_no_logs,
        request_shutdown=None,
        hass_core=hass_core,
    )

    query = """
    query {
      entities {
        nodes {
          entityId
          attributes
        }
      }
    }
    """
    result = await schema.execute(query)
    assert result.errors is None, result.errors
    assert result.data is not None

    attrs_json = result.data["entities"]["nodes"][0]["attributes"]
    attrs = json.loads(attrs_json)

    assert attrs["unit_of_measurement"] == "%"
    assert attrs["device_class"] == "humidity"
    assert attrs["friendly_name"] == "Bathroom Humidity"
    assert attrs["nested"]["key"] == "value"
    assert attrs["list"] == [1, 2, 3]
