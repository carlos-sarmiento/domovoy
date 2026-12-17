from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.core.app_infra import AppStatus
from domovoy.plugins.servents import ServentsPlugin
from domovoy.plugins.servents.exceptions import ServentCreationTimeoutError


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


class TestEventBasedEntityWaiting:
    """Tests for event-based entity creation waiting."""

    async def test_entity_already_exists_returns_immediately(self) -> None:
        """When the entity already exists in cache, _create_entity returns without waiting."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        entity_config = MagicMock()
        entity_config.servent_id = "my-sensor"
        entity_config.app_name = None
        device_config = MagicMock()
        device_config.app_name = "test_app"
        device_config.is_global = False

        # Mock the service call
        mock_hass.services.servents.create_entity = AsyncMock()

        # Entity already exists in cache
        mock_hass.get_entity_id_by_attribute.return_value = ["sensor.test_sensor"]

        await plugin._create_entity(entity_config, device_config, wait_for_creation=True)

        # Should not have registered any listener since entity was found immediately
        mock_callbacks.listen_event.assert_not_called()

    async def test_entity_appears_via_state_changed_event(self) -> None:
        """When entity appears via state_changed event, the wait completes successfully."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        entity_config = MagicMock()
        entity_config.servent_id = "my-sensor"
        entity_config.app_name = None
        device_config = MagicMock()
        device_config.app_name = "test_app"
        device_config.is_global = False

        mock_hass.services.servents.create_entity = AsyncMock()

        # Entity does not exist initially
        mock_hass.get_entity_id_by_attribute.return_value = []

        captured_callback = None

        def capture_listen_event(event: str, callback: Any, **kwargs: Any) -> str:
            nonlocal captured_callback
            captured_callback = callback
            return "callback_123"

        mock_callbacks.listen_event.side_effect = capture_listen_event

        async def simulate_entity_creation() -> None:
            # Wait for the callback to be registered
            while captured_callback is None:
                await asyncio.sleep(0.01)

            # Simulate a state_changed event with our servent_id
            captured_callback(
                data={
                    "new_state": {
                        "attributes": {"servent_id": "test_app-my-sensor"},
                    },
                },
            )

        # Run the entity creation and the simulation concurrently
        await asyncio.gather(
            plugin._create_entity(entity_config, device_config, wait_for_creation=True),
            simulate_entity_creation(),
        )

        # Callback should have been cleaned up
        mock_callbacks.cancel_callback.assert_called_once_with("callback_123")

    async def test_timeout_raises_when_entity_never_appears(self) -> None:
        """When entity never appears within timeout, ServentCreationTimeoutError is raised."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        entity_config = MagicMock()
        entity_config.servent_id = "missing-sensor"
        entity_config.app_name = None
        device_config = MagicMock()
        device_config.app_name = "test_app"
        device_config.is_global = False

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = []
        mock_callbacks.listen_event.return_value = "callback_456"

        # Use a real but very short timeout by monkeypatching the timeout value
        original_wait_for = asyncio.wait_for

        async def short_timeout_wait_for(coro, *, timeout):
            return await original_wait_for(coro, timeout=0.01)

        with patch("domovoy.plugins.servents.asyncio.wait_for", side_effect=short_timeout_wait_for):
            with pytest.raises(ServentCreationTimeoutError):
                await plugin._create_entity(entity_config, device_config, wait_for_creation=True)

        # Callback should still be cleaned up even after timeout
        mock_callbacks.cancel_callback.assert_called_once_with("callback_456")

    async def test_callback_cleaned_up_on_success(self) -> None:
        """The state_changed listener is always cancelled after successful wait."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        entity_config = MagicMock()
        entity_config.servent_id = "cleanup-sensor"
        entity_config.app_name = None
        device_config = MagicMock()
        device_config.app_name = "test_app"
        device_config.is_global = False

        mock_hass.services.servents.create_entity = AsyncMock()

        # First call returns empty (before listener), second call returns entity (after listener registered)
        mock_hass.get_entity_id_by_attribute.side_effect = [[], ["sensor.test"]]
        mock_callbacks.listen_event.return_value = "callback_789"

        await plugin._create_entity(entity_config, device_config, wait_for_creation=True)

        # Callback should have been cleaned up via finally block
        mock_callbacks.cancel_callback.assert_called_once_with("callback_789")

    async def test_no_wait_when_wait_for_creation_false(self) -> None:
        """When wait_for_creation=False, no waiting logic is executed."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        entity_config = MagicMock()
        entity_config.servent_id = "no-wait-sensor"
        entity_config.app_name = None
        device_config = MagicMock()
        device_config.app_name = "test_app"
        device_config.is_global = False

        mock_hass.services.servents.create_entity = AsyncMock()

        await plugin._create_entity(entity_config, device_config, wait_for_creation=False)

        mock_hass.get_entity_id_by_attribute.assert_not_called()
        mock_callbacks.listen_event.assert_not_called()

    async def test_initializing_app_uses_polling_fallback(self) -> None:
        """Callbacks registered during initialize cannot receive events yet."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        plugin._wrapper.status = AppStatus.INITIALIZING

        entity_config = MagicMock()
        entity_config.servent_id = "startup-sensor"
        entity_config.app_name = None
        device_config = MagicMock()
        device_config.app_name = "test_app"
        device_config.is_global = False

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.side_effect = [[], [], ["sensor.startup"]]

        with patch("domovoy.plugins.servents.asyncio.sleep", new_callable=AsyncMock):
            await plugin._create_entity(entity_config, device_config, wait_for_creation=True)

        mock_callbacks.listen_event.assert_not_called()

    async def test_unrelated_state_change_does_not_trigger_event(self) -> None:
        """State changes for unrelated entities do not trigger the wait event."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        entity_config = MagicMock()
        entity_config.servent_id = "target-sensor"
        entity_config.app_name = None
        device_config = MagicMock()
        device_config.app_name = "test_app"
        device_config.is_global = False

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = []

        captured_callback = None

        def capture_listen_event(event: str, callback: Any, **kwargs: Any) -> str:
            nonlocal captured_callback
            captured_callback = callback
            return "callback_unrelated"

        mock_callbacks.listen_event.side_effect = capture_listen_event

        async def simulate_unrelated_then_target() -> None:
            while captured_callback is None:
                await asyncio.sleep(0.01)

            # Send an unrelated state change (wrong servent_id)
            captured_callback(
                data={
                    "new_state": {
                        "attributes": {"servent_id": "test_app-wrong-sensor"},
                    },
                },
            )
            # Small delay to ensure event is not set
            await asyncio.sleep(0.05)

            # Now send the correct one
            captured_callback(
                data={
                    "new_state": {
                        "attributes": {"servent_id": "test_app-target-sensor"},
                    },
                },
            )

        await asyncio.gather(
            plugin._create_entity(entity_config, device_config, wait_for_creation=True),
            simulate_unrelated_then_target(),
        )

        mock_callbacks.cancel_callback.assert_called_once_with("callback_unrelated")

    async def test_state_change_with_no_new_state_ignored(self) -> None:
        """State changes with no new_state (entity deletion) are ignored."""
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        entity_config = MagicMock()
        entity_config.servent_id = "delete-test"
        entity_config.app_name = None
        device_config = MagicMock()
        device_config.app_name = "test_app"
        device_config.is_global = False

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = []

        captured_callback = None

        def capture_listen_event(event: str, callback: Any, **kwargs: Any) -> str:
            nonlocal captured_callback
            captured_callback = callback
            return "callback_del"

        mock_callbacks.listen_event.side_effect = capture_listen_event

        async def simulate_deletion_then_creation() -> None:
            while captured_callback is None:
                await asyncio.sleep(0.01)

            # Send state change with no new_state (entity deletion)
            captured_callback(data={"new_state": None})
            await asyncio.sleep(0.05)

            # Send the correct creation event
            captured_callback(
                data={
                    "new_state": {
                        "attributes": {"servent_id": "test_app-delete-test"},
                    },
                },
            )

        await asyncio.gather(
            plugin._create_entity(entity_config, device_config, wait_for_creation=True),
            simulate_deletion_then_creation(),
        )

        mock_callbacks.cancel_callback.assert_called_once_with("callback_del")
