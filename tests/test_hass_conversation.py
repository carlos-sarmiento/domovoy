"""Tests for Conversation / Assist bridge.

Covers:
  - converse(text, language=..., agent_id=..., conversation_id=...) WebSocket command
  - listen_sentence(patterns, callback) trigger registration
  - ConversationResult typed parsing (response_type, response_text, intent, conversation_id)
  - HA-disabled error handling
  - Multi-turn conversation ID continuity
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass.conversation import ConversationResult


class TestConversationResult:
    """Unit tests for ConversationResult dataclass and parsing."""

    def test_parse_intent_response(self):
        """Parse a successful intent recognition response."""
        data = {
            "conversation_id": "abc-123",
            "response": {
                "response_type": "intent",
                "speech": {"plain": "Turning on the hallway light"},
                "intent": {"name": "light.turn_on"},
            },
        }
        result = ConversationResult.from_dict(data)
        assert result.response_type == "intent"
        assert result.response_text == "Turning on the hallway light"
        assert result.intent == "light.turn_on"
        assert result.conversation_id == "abc-123"
        assert result.intent_error is None

    def test_parse_action_done_response(self):
        """Parse an action_done response (service was called)."""
        data = {
            "conversation_id": "xyz-789",
            "response": {
                "response_type": "action_done",
                "speech": {"plain": "I've set the temperature to 72 degrees"},
            },
        }
        result = ConversationResult.from_dict(data)
        assert result.response_type == "action_done"
        assert result.response_text == "I've set the temperature to 72 degrees"
        assert result.intent is None
        assert result.conversation_id == "xyz-789"

    def test_parse_intent_error_response(self):
        """Parse an intent_error response (failed to recognize)."""
        data = {
            "conversation_id": "def-456",
            "response": {
                "response_type": "intent_error",
                "speech": {"plain": "Sorry, I didn't understand that"},
                "intent_error": "Could not recognize the command",
            },
        }
        result = ConversationResult.from_dict(data)
        assert result.response_type == "intent_error"
        assert result.response_text == "Sorry, I didn't understand that"
        assert result.intent_error == "Could not recognize the command"
        assert result.conversation_id == "def-456"

    def test_parse_generic_error_response(self):
        """Parse a generic error response."""
        data = {
            "conversation_id": "err-999",
            "response": {
                "response_type": "error",
                "speech": {"plain": "An error occurred"},
            },
        }
        result = ConversationResult.from_dict(data)
        assert result.response_type == "error"
        assert result.response_text == "An error occurred"
        assert result.conversation_id == "err-999"

    def test_parse_missing_fields(self):
        """Handle missing optional fields gracefully."""
        data = {
            "conversation_id": "partial-id",
            "response": {
                "response_type": "intent",
                "speech": {"plain": "Hello"},
            },
        }
        result = ConversationResult.from_dict(data)
        assert result.response_type == "intent"
        assert result.response_text == "Hello"
        assert result.intent is None  # absent → None
        assert result.intent_error is None  # absent → None
        assert result.conversation_id == "partial-id"

    def test_parse_empty_response_dict(self):
        """Handle completely empty response dict."""
        data: dict[str, Any] = {}
        result = ConversationResult.from_dict(data)
        assert result.response_type == "error"
        assert result.response_text == ""
        assert result.conversation_id == ""

    def test_parse_real_ha_speech_plain_dict_shape(self):
        """Regression: real HA sends speech.plain as a dict
        ({"speech": "<text>", "extra_data": ...}); the text must be extracted
        from plain.speech, not str(dict)."""
        data = {
            "conversation_id": "real-1",
            "response": {
                "response_type": "action_done",
                "speech": {
                    "plain": {
                        "speech": "Turning on the hallway light",
                        "extra_data": None,
                    },
                },
            },
        }
        result = ConversationResult.from_dict(data)
        assert result.response_text == "Turning on the hallway light"

    def test_parse_invalid_response_type_defaults_to_error(self):
        """Validate response_type and default to error on invalid."""
        data = {
            "conversation_id": "test-id",
            "response": {
                "response_type": "invalid_type",
                "speech": {"plain": "test"},
            },
        }
        result = ConversationResult.from_dict(data)
        assert result.response_type == "error"


    def test_equality(self):
        """Test ConversationResult equality."""
        r1 = ConversationResult(
            response_type="intent",
            response_text="Hello",
            conversation_id="id-1",
            intent="light.turn_on",
        )
        r2 = ConversationResult(
            response_type="intent",
            response_text="Hello",
            conversation_id="id-1",
            intent="light.turn_on",
        )
        r3 = ConversationResult(
            response_type="error",
            response_text="Failed",
            conversation_id="id-2",
        )
        assert r1 == r2
        assert r1 != r3


class TestConverseMethod:
    """Integration tests for HassPlugin.converse()."""

    @pytest.mark.asyncio
    async def test_converse_basic_request(self):
        """Test a basic converse call sends the correct WS payload."""
        mock_hass_core = AsyncMock()
        mock_hass_core.send_raw_command = AsyncMock(
            return_value={
                "conversation_id": "conv-123",
                "response": {
                    "response_type": "intent",
                    "speech": {"plain": "Turning on the light"},
                    "intent": {"name": "light.turn_on"},
                },
            }
        )

        from domovoy.plugins.hass import HassPlugin

        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, mock_hass_core)

        result = await hass_plugin.converse("turn on the light")

        # Verify send_raw_command was called correctly
        mock_hass_core.send_raw_command.assert_called_once_with(
            "conversation/process",
            {"text": "turn on the light"},
        )

        # Verify response parsing
        assert result.response_type == "intent"
        assert result.response_text == "Turning on the light"
        assert result.intent == "light.turn_on"
        assert result.conversation_id == "conv-123"

    @pytest.mark.asyncio
    async def test_converse_with_language(self):
        """Test converse with language parameter."""
        mock_hass_core = AsyncMock()
        mock_hass_core.send_raw_command = AsyncMock(
            return_value={
                "conversation_id": "conv-456",
                "response": {"response_type": "action_done", "speech": {"plain": "OK"}},
            }
        )

        from domovoy.plugins.hass import HassPlugin

        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, mock_hass_core)

        await hass_plugin.converse("enciende la luz", language="es")

        mock_hass_core.send_raw_command.assert_called_once_with(
            "conversation/process",
            {"text": "enciende la luz", "language": "es"},
        )

    @pytest.mark.asyncio
    async def test_converse_with_agent_id(self):
        """Test converse with agent_id parameter."""
        mock_hass_core = AsyncMock()
        mock_hass_core.send_raw_command = AsyncMock(
            return_value={
                "conversation_id": "conv-789",
                "response": {"response_type": "intent", "speech": {"plain": "OK"}},
            }
        )

        from domovoy.plugins.hass import HassPlugin

        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, mock_hass_core)

        await hass_plugin.converse("hello", agent_id="custom_agent")

        mock_hass_core.send_raw_command.assert_called_once_with(
            "conversation/process",
            {"text": "hello", "agent_id": "custom_agent"},
        )

    @pytest.mark.asyncio
    async def test_converse_multi_turn_conversation_id(self):
        """Test that conversation_id from prior response is used in follow-up."""
        mock_hass_core = AsyncMock()
        conv_id = str(uuid.uuid4())
        mock_hass_core.send_raw_command = AsyncMock(
            return_value={
                "conversation_id": conv_id,
                "response": {
                    "response_type": "intent",
                    "speech": {"plain": "Setting brightness to 50%"},
                },
            }
        )

        from domovoy.plugins.hass import HassPlugin

        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, mock_hass_core)

        # Follow-up with explicit conversation_id
        result = await hass_plugin.converse(
            "make it brighter",
            conversation_id=conv_id,
        )

        mock_hass_core.send_raw_command.assert_called_once_with(
            "conversation/process",
            {"text": "make it brighter", "conversation_id": conv_id},
        )
        assert result.conversation_id == conv_id

    @pytest.mark.asyncio
    async def test_converse_all_parameters(self):
        """Test converse with all optional parameters."""
        mock_hass_core = AsyncMock()
        conv_id = "conv-full-test"
        mock_hass_core.send_raw_command = AsyncMock(
            return_value={
                "conversation_id": conv_id,
                "response": {"response_type": "action_done", "speech": {"plain": "Done"}},
            }
        )

        from domovoy.plugins.hass import HassPlugin

        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, mock_hass_core)

        await hass_plugin.converse(
            "turn off everything",
            language="en",
            agent_id="homeassistant",
            conversation_id=conv_id,
        )

        mock_hass_core.send_raw_command.assert_called_once_with(
            "conversation/process",
            {
                "text": "turn off everything",
                "language": "en",
                "agent_id": "homeassistant",
                "conversation_id": conv_id,
            },
        )

    @pytest.mark.asyncio
    async def test_converse_hass_disabled_raises(self):
        """Test that converse raises when HA is not configured."""
        from domovoy.plugins.hass import HassPlugin

        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, None)  # No HassCore

        with pytest.raises(DomovoyHassNotEnabledError):
            await hass_plugin.converse("hello")

    @pytest.mark.asyncio
    async def test_converse_malformed_response_returns_error(self):
        """Test that a malformed WS response is handled gracefully."""
        mock_hass_core = AsyncMock()
        mock_hass_core.send_raw_command = AsyncMock(return_value="not a dict")

        from domovoy.plugins.hass import HassPlugin

        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, mock_hass_core)

        result = await hass_plugin.converse("test")

        assert result.response_type == "error"
        assert result.response_text == "No response from Assist pipeline"

    @pytest.mark.asyncio
    async def test_converse_none_response_returns_error(self):
        """Test that a None WS response is handled gracefully."""
        mock_hass_core = AsyncMock()
        mock_hass_core.send_raw_command = AsyncMock(return_value=None)

        from domovoy.plugins.hass import HassPlugin

        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, mock_hass_core)

        result = await hass_plugin.converse("test")

        assert result.response_type == "error"
        assert result.response_text == "No response from Assist pipeline"


class TestListenSentenceMethod:
    """Integration tests for HassPlugin.listen_sentence()."""

    @pytest.mark.asyncio
    async def test_listen_sentence_single_pattern(self):
        """Test listen_sentence with a single pattern string."""
        from domovoy.plugins.hass import HassPlugin

        mock_hass_core = MagicMock()
        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, mock_hass_core)

        # Mock listen_trigger to return a callback ID
        listen_trigger_mock = AsyncMock(return_value="callback-id-1")
        hass_plugin.listen_trigger = listen_trigger_mock  # type: ignore[assignment]

        callback = AsyncMock()
        callback_id = await hass_plugin.listen_sentence("turn on the lights", callback)

        # Verify listen_trigger was called with a conversation trigger
        listen_trigger_mock.assert_called_once()
        call_args = listen_trigger_mock.call_args
        trigger_dict = call_args[0][0]

        assert trigger_dict["platform"] == "conversation"
        assert trigger_dict["text"] == "turn on the lights"

        # Verify return value
        assert callback_id == "callback-id-1"

    @pytest.mark.asyncio
    async def test_listen_sentence_multiple_patterns(self):
        """Test listen_sentence with multiple sentence patterns."""
        from domovoy.plugins.hass import HassPlugin

        mock_hass_core = MagicMock()
        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, mock_hass_core)

        # Mock listen_trigger to return different IDs
        listen_trigger_mock = AsyncMock(
            side_effect=["callback-id-1", "callback-id-2", "callback-id-3"]
        )
        hass_plugin.listen_trigger = listen_trigger_mock  # type: ignore[assignment]

        callback = AsyncMock()
        patterns = ["open the pool", "pool time", "activate pool"]
        callback_id = await hass_plugin.listen_sentence(patterns, callback)

        # Verify listen_trigger was called once per pattern
        assert listen_trigger_mock.call_count == 3

        # Verify each call has the right pattern
        calls = listen_trigger_mock.call_args_list
        for i, pattern in enumerate(patterns):
            trigger_dict = calls[i][0][0]
            assert trigger_dict["platform"] == "conversation"
            assert trigger_dict["text"] == pattern

        # Return value is the first callback ID
        assert callback_id == "callback-id-1"

    @pytest.mark.asyncio
    async def test_listen_sentence_hass_disabled_raises(self):
        """Test that listen_sentence raises when HA is not configured."""
        from domovoy.plugins.hass import HassPlugin

        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, None)  # No HassCore

        callback = AsyncMock()
        with pytest.raises(DomovoyHassNotEnabledError):
            await hass_plugin.listen_sentence("hello", callback)

    @pytest.mark.asyncio
    async def test_listen_sentence_empty_patterns_list(self):
        """Test listen_sentence with an empty list of patterns."""
        from domovoy.plugins.hass import HassPlugin

        mock_hass_core = MagicMock()
        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, mock_hass_core)

        listen_trigger_mock = AsyncMock()
        hass_plugin.listen_trigger = listen_trigger_mock  # type: ignore[assignment]

        callback = AsyncMock()
        callback_id = await hass_plugin.listen_sentence([], callback)

        # No listen_trigger calls
        listen_trigger_mock.assert_not_called()

        # Return value is empty string (fallback)
        assert callback_id == ""

    @pytest.mark.asyncio
    async def test_listen_sentence_trigger_dict_format(self):
        """Verify the trigger dict format matches HA's conversation platform."""
        from domovoy.plugins.hass import HassPlugin

        mock_hass_core = MagicMock()
        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, mock_hass_core)

        listen_trigger_mock = AsyncMock(return_value="id")
        hass_plugin.listen_trigger = listen_trigger_mock  # type: ignore[assignment]

        await hass_plugin.listen_sentence("test phrase", AsyncMock())

        # Extract the trigger dict
        trigger_dict = listen_trigger_mock.call_args[0][0]

        # Verify it has exactly the right fields
        assert trigger_dict == {
            "platform": "conversation",
            "text": "test phrase",
        }

    @pytest.mark.asyncio
    async def test_listen_sentence_with_tuple_patterns(self):
        """Test listen_sentence with patterns as a tuple (Sequence)."""
        from domovoy.plugins.hass import HassPlugin

        mock_hass_core = MagicMock()
        mock_wrapper = MagicMock()
        hass_plugin = HassPlugin("test", mock_wrapper, mock_hass_core)

        listen_trigger_mock = AsyncMock(
            side_effect=["id-1", "id-2"]
        )
        hass_plugin.listen_trigger = listen_trigger_mock  # type: ignore[assignment]

        patterns = ("activate scene", "scene on")
        callback_id = await hass_plugin.listen_sentence(patterns, AsyncMock())

        assert listen_trigger_mock.call_count == 2
        assert callback_id == "id-1"
