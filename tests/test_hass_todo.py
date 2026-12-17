"""Tests for To-do list helpers.

Coverage:
- HassPlugin.get_todo_items: mocked HA service response parsing (basic + status filter), typed parse, malformed skip, HA-disabled raises.
- HassPlugin.add_todo_item: service call golden tests, due date ISO formatting, optional description.
- HassPlugin.update_todo_item: service call args coercion (rename, due_date, description), optional fields.
- HassPlugin.complete_todo_item: service call with status=completed.
- HassPlugin.remove_todo_item: service call.
- TodoItem dataclass: typed fields, frozen immutability.
"""

from __future__ import annotations

import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass import HassPlugin, TodoItem
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id


def _make_hass_plugin() -> tuple[HassPlugin, MagicMock]:
    """Create a HassPlugin with mocked HassCore."""
    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()

    mock_core = MagicMock()
    plugin = HassPlugin("hass", wrapper, mock_core)
    return plugin, mock_core


_LIST_ENTITY = get_type_instance_for_entity_id("todo.chores")

# Minimal HA todo/get_items response
_HA_RESPONSE_BASIC: dict[str, Any] = {
    "items": [
        {
            "summary": "Replace HVAC filter",
            "uid": "item_1",
            "status": "needs_action",
            "due": "2024-12-31",
            "description": "Annual maintenance",
        },
    ]
}

_HA_RESPONSE_NO_DUE: dict[str, Any] = {
    "items": [
        {
            "summary": "Mow lawn",
            "uid": "item_2",
            "status": "needs_action",
        },
    ]
}

_HA_RESPONSE_EMPTY: dict[str, Any] = {"items": []}

_HA_RESPONSE_MULTIPLE: dict[str, Any] = {
    "items": [
        {
            "summary": "First task",
            "uid": "uid_1",
            "status": "needs_action",
        },
        {
            "summary": "Second task",
            "uid": "uid_2",
            "status": "completed",
            "due": "2024-06-15",
        },
    ]
}


class TestTodoItem:
    """TodoItem dataclass tests."""

    def test_todo_item_frozen(self) -> None:
        """TodoItem instances are frozen."""
        item = TodoItem(
            summary="Test",
            uid="uid_1",
            status="needs_action",
        )
        with pytest.raises(AttributeError):
            item.summary = "Changed"  # type: ignore

    def test_todo_item_with_due_and_description(self) -> None:
        """TodoItem can carry optional due and description."""
        due_date = datetime.date(2024, 12, 31)
        item = TodoItem(
            summary="Task",
            uid="uid_1",
            status="needs_action",
            due=due_date,
            description="Details",
        )
        assert item.due == due_date
        assert item.description == "Details"

    def test_todo_item_optional_fields_default_none(self) -> None:
        """TodoItem omitted optional fields default to None."""
        item = TodoItem(
            summary="Task",
            uid="uid_1",
            status="completed",
        )
        assert item.due is None
        assert item.description is None


class TestHassPluginGetTodoItems:
    """Tests for HassPlugin.get_todo_items."""

    @pytest.mark.asyncio
    async def test_basic_item_parsed(self) -> None:
        """get_todo_items parses a basic to-do item."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock(return_value=_HA_RESPONSE_BASIC)

        items = await plugin.get_todo_items(_LIST_ENTITY)

        assert len(items) == 1
        item = items[0]
        assert item.summary == "Replace HVAC filter"
        assert item.uid == "item_1"
        assert item.status == "needs_action"
        assert item.due == datetime.date(2024, 12, 31)
        assert item.description == "Annual maintenance"

    @pytest.mark.asyncio
    async def test_item_without_due(self) -> None:
        """get_todo_items handles items without due dates."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock(return_value=_HA_RESPONSE_NO_DUE)

        items = await plugin.get_todo_items(_LIST_ENTITY)

        assert len(items) == 1
        item = items[0]
        assert item.summary == "Mow lawn"
        assert item.due is None

    @pytest.mark.asyncio
    async def test_multiple_items(self) -> None:
        """get_todo_items returns multiple items."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock(return_value=_HA_RESPONSE_MULTIPLE)

        items = await plugin.get_todo_items(_LIST_ENTITY)

        assert len(items) == 2
        assert items[0].summary == "First task"
        assert items[1].summary == "Second task"
        assert items[1].due == datetime.date(2024, 6, 15)

    @pytest.mark.asyncio
    async def test_empty_items(self) -> None:
        """get_todo_items returns empty list when no items."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock(return_value=_HA_RESPONSE_EMPTY)

        items = await plugin.get_todo_items(_LIST_ENTITY)

        assert items == []

    @pytest.mark.asyncio
    async def test_status_filter_passed(self) -> None:
        """get_todo_items passes status filter to service call."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock(return_value=_HA_RESPONSE_BASIC)

        await plugin.get_todo_items(_LIST_ENTITY, status="completed")

        mock_core.call_service.assert_awaited_once()
        call_args = mock_core.call_service.call_args
        assert call_args.kwargs["service_data"]["status"] == "completed"

    @pytest.mark.asyncio
    async def test_status_filter_not_passed_when_none(self) -> None:
        """get_todo_items omits status when None."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock(return_value=_HA_RESPONSE_EMPTY)

        await plugin.get_todo_items(_LIST_ENTITY, status=None)

        mock_core.call_service.assert_awaited_once()
        call_args = mock_core.call_service.call_args
        assert "status" not in call_args.kwargs["service_data"]

    @pytest.mark.asyncio
    async def test_item_with_empty_uid(self) -> None:
        """get_todo_items accepts items with missing/empty uid (still creates item)."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock(
            return_value={
                "items": [
                    {
                        "summary": "Item with uid",
                        "uid": "uid_1",
                        "status": "needs_action",
                    },
                    {
                        # Missing uid defaults to empty string
                        "summary": "Item without uid",
                        "status": "needs_action",
                    },
                ]
            }
        )

        items = await plugin.get_todo_items(_LIST_ENTITY)

        # Both items are created (uid can be empty)
        assert len(items) == 2
        assert items[0].uid == "uid_1"
        assert items[1].uid == ""  # Empty when missing

    @pytest.mark.asyncio
    async def test_invalid_due_date_skipped(self) -> None:
        """get_todo_items skips invalid due dates (sets to None)."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock(
            return_value={
                "items": [
                    {
                        "summary": "Bad date item",
                        "uid": "uid_1",
                        "status": "needs_action",
                        "due": "NOT-A-DATE",
                    },
                ]
            }
        )

        items = await plugin.get_todo_items(_LIST_ENTITY)

        assert len(items) == 1
        item = items[0]
        assert item.summary == "Bad date item"
        assert item.due is None  # Invalid date set to None

    @pytest.mark.asyncio
    async def test_ha_disabled_raises(self) -> None:
        """get_todo_items raises when HA is not configured."""
        wrapper = MagicMock()
        wrapper.get_app_name_for_logs.return_value = "test_app"
        wrapper.logger = MagicMock()
        plugin = HassPlugin("hass", wrapper, None)

        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.get_todo_items(_LIST_ENTITY)

    @pytest.mark.asyncio
    async def test_non_dict_response_returns_empty(self) -> None:
        """get_todo_items returns empty list for non-dict response."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock(return_value=[])

        items = await plugin.get_todo_items(_LIST_ENTITY)

        assert items == []

    @pytest.mark.asyncio
    async def test_non_list_items_returns_empty(self) -> None:
        """get_todo_items returns empty list when items is not a list."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock(return_value={"items": "not a list"})

        items = await plugin.get_todo_items(_LIST_ENTITY)

        assert items == []

    @pytest.mark.asyncio
    async def test_service_call_args(self) -> None:
        """get_todo_items calls service with correct args."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock(return_value=_HA_RESPONSE_EMPTY)

        await plugin.get_todo_items(_LIST_ENTITY)

        mock_core.call_service.assert_awaited_once()
        call_args = mock_core.call_service.call_args
        assert call_args.kwargs["domain"] == "todo"
        assert call_args.kwargs["service"] == "get_items"
        assert call_args.kwargs["service_data"]["entity_id"] == str(_LIST_ENTITY)


class TestHassPluginAddTodoItem:
    """Tests for HassPlugin.add_todo_item."""

    @pytest.mark.asyncio
    async def test_add_item_basic(self) -> None:
        """add_todo_item calls service with summary."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock()

        await plugin.add_todo_item(_LIST_ENTITY, "New task")

        mock_core.call_service.assert_awaited_once()
        call_args = mock_core.call_service.call_args
        assert call_args.kwargs["domain"] == "todo"
        assert call_args.kwargs["service"] == "add_item"
        assert call_args.kwargs["service_data"]["entity_id"] == str(_LIST_ENTITY)
        assert call_args.kwargs["service_data"]["item"] == "New task"

    @pytest.mark.asyncio
    async def test_add_item_with_due_date(self) -> None:
        """add_todo_item formats due date as ISO string."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock()

        due = datetime.date(2024, 12, 31)
        await plugin.add_todo_item(_LIST_ENTITY, "New task", due=due)

        call_args = mock_core.call_service.call_args
        assert call_args.kwargs["service_data"]["due_date"] == "2024-12-31"

    @pytest.mark.asyncio
    async def test_add_item_with_description(self) -> None:
        """add_todo_item includes description when provided."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock()

        await plugin.add_todo_item(
            _LIST_ENTITY,
            "New task",
            description="Task details",
        )

        call_args = mock_core.call_service.call_args
        assert call_args.kwargs["service_data"]["description"] == "Task details"

    @pytest.mark.asyncio
    async def test_add_item_with_all_fields(self) -> None:
        """add_todo_item accepts all optional fields."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock()

        due = datetime.date(2025, 1, 15)
        await plugin.add_todo_item(
            _LIST_ENTITY,
            "Filter replacement",
            due=due,
            description="Annual HVAC maintenance",
        )

        call_args = mock_core.call_service.call_args
        assert call_args.kwargs["service_data"]["entity_id"] == str(_LIST_ENTITY)
        assert call_args.kwargs["service_data"]["item"] == "Filter replacement"
        assert call_args.kwargs["service_data"]["due_date"] == "2025-01-15"
        assert call_args.kwargs["service_data"]["description"] == "Annual HVAC maintenance"

    @pytest.mark.asyncio
    async def test_add_item_ha_disabled_raises(self) -> None:
        """add_todo_item raises when HA is not configured."""
        wrapper = MagicMock()
        wrapper.get_app_name_for_logs.return_value = "test_app"
        plugin = HassPlugin("hass", wrapper, None)

        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.add_todo_item(_LIST_ENTITY, "New task")


class TestHassPluginUpdateTodoItem:
    """Tests for HassPlugin.update_todo_item."""

    @pytest.mark.asyncio
    async def test_update_item_rename(self) -> None:
        """update_todo_item with summary uses rename kwarg."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock()

        await plugin.update_todo_item(_LIST_ENTITY, "uid_1", summary="Updated task")

        call_args = mock_core.call_service.call_args
        assert call_args.kwargs["domain"] == "todo"
        assert call_args.kwargs["service"] == "update_item"
        assert call_args.kwargs["service_data"]["entity_id"] == str(_LIST_ENTITY)
        assert call_args.kwargs["service_data"]["item"] == "uid_1"
        assert call_args.kwargs["service_data"]["rename"] == "Updated task"

    @pytest.mark.asyncio
    async def test_update_item_due_date(self) -> None:
        """update_todo_item with due formats as ISO string."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock()

        due = datetime.date(2025, 3, 15)
        await plugin.update_todo_item(_LIST_ENTITY, "uid_1", due=due)

        call_args = mock_core.call_service.call_args
        assert call_args.kwargs["service_data"]["due_date"] == "2025-03-15"

    @pytest.mark.asyncio
    async def test_update_item_description(self) -> None:
        """update_todo_item with description includes it."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock()

        await plugin.update_todo_item(
            _LIST_ENTITY,
            "uid_1",
            description="Updated notes",
        )

        call_args = mock_core.call_service.call_args
        assert call_args.kwargs["service_data"]["description"] == "Updated notes"

    @pytest.mark.asyncio
    async def test_update_item_multiple_fields(self) -> None:
        """update_todo_item can update multiple fields at once."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock()

        due = datetime.date(2025, 4, 1)
        await plugin.update_todo_item(
            _LIST_ENTITY,
            "uid_1",
            summary="Renamed task",
            due=due,
            description="New description",
        )

        call_args = mock_core.call_service.call_args
        assert call_args.kwargs["service_data"]["rename"] == "Renamed task"
        assert call_args.kwargs["service_data"]["due_date"] == "2025-04-01"
        assert call_args.kwargs["service_data"]["description"] == "New description"

    @pytest.mark.asyncio
    async def test_update_item_no_optional_fields(self) -> None:
        """update_todo_item with no optional fields only sends entity_id and item."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock()

        await plugin.update_todo_item(_LIST_ENTITY, "uid_1")

        call_args = mock_core.call_service.call_args
        assert call_args.kwargs["service_data"]["entity_id"] == str(_LIST_ENTITY)
        assert call_args.kwargs["service_data"]["item"] == "uid_1"
        assert "rename" not in call_args.kwargs["service_data"]
        assert "due_date" not in call_args.kwargs["service_data"]
        assert "description" not in call_args.kwargs["service_data"]

    @pytest.mark.asyncio
    async def test_update_item_ha_disabled_raises(self) -> None:
        """update_todo_item raises when HA is not configured."""
        wrapper = MagicMock()
        wrapper.get_app_name_for_logs.return_value = "test_app"
        plugin = HassPlugin("hass", wrapper, None)

        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.update_todo_item(_LIST_ENTITY, "uid_1")


class TestHassPluginCompleteTodoItem:
    """Tests for HassPlugin.complete_todo_item."""

    @pytest.mark.asyncio
    async def test_complete_item(self) -> None:
        """complete_todo_item calls update_item with status=completed."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock()

        await plugin.complete_todo_item(_LIST_ENTITY, "uid_1")

        mock_core.call_service.assert_awaited_once()
        call_args = mock_core.call_service.call_args
        assert call_args.kwargs["domain"] == "todo"
        assert call_args.kwargs["service"] == "update_item"
        assert call_args.kwargs["service_data"]["entity_id"] == str(_LIST_ENTITY)
        assert call_args.kwargs["service_data"]["item"] == "uid_1"
        assert call_args.kwargs["service_data"]["status"] == "completed"

    @pytest.mark.asyncio
    async def test_complete_item_ha_disabled_raises(self) -> None:
        """complete_todo_item raises when HA is not configured."""
        wrapper = MagicMock()
        wrapper.get_app_name_for_logs.return_value = "test_app"
        plugin = HassPlugin("hass", wrapper, None)

        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.complete_todo_item(_LIST_ENTITY, "uid_1")


class TestHassPluginRemoveTodoItem:
    """Tests for HassPlugin.remove_todo_item."""

    @pytest.mark.asyncio
    async def test_remove_item(self) -> None:
        """remove_todo_item calls remove_item service."""
        plugin, mock_core = _make_hass_plugin()
        mock_core.call_service = AsyncMock()

        await plugin.remove_todo_item(_LIST_ENTITY, "uid_1")

        mock_core.call_service.assert_awaited_once()
        call_args = mock_core.call_service.call_args
        assert call_args.kwargs["domain"] == "todo"
        assert call_args.kwargs["service"] == "remove_item"
        assert call_args.kwargs["service_data"]["entity_id"] == str(_LIST_ENTITY)
        assert call_args.kwargs["service_data"]["item"] == "uid_1"

    @pytest.mark.asyncio
    async def test_remove_item_ha_disabled_raises(self) -> None:
        """remove_todo_item raises when HA is not configured."""
        wrapper = MagicMock()
        wrapper.get_app_name_for_logs.return_value = "test_app"
        plugin = HassPlugin("hass", wrapper, None)

        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.remove_todo_item(_LIST_ENTITY, "uid_1")
