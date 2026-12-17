"""Tests for Text entity (create_text / ServEntText).

Covers:
- create_text config wiring (mode, min_length, max_length, pattern, defaults)
- TextConfig validation (min_length/max_length/pattern constraints)
- TextMode enum values
- ServEntText.get_state() -> str | None typed parsing
- ServEntText.set_to(str) validation (length, pattern) before service call
- on_change typed str callbacks via the existing _setup_entity_on_change path
- inventory registration via _register_entity
- availability inheritance from ServEntEntity base (set_unavailable/set_available)
"""

# ruff: noqa: FBT001, FBT002

from __future__ import annotations

import re
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.app_infra import AppStatus
from domovoy.plugins.servents import ServentsPlugin
from domovoy.plugins.servents.entities import ServEntText
from domovoy.plugins.servents.text import TextConfig, TextMode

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


async def _invoke_as_listen_state_would(wrapper_callback: Any, *, old: Any, new: Any) -> None:
    """Invoke a captured on_change wrapper the way listen_state dispatches it."""
    await wrapper_callback(old=old, new=new)


# ---------------------------------------------------------------------------
# TextMode enum
# ---------------------------------------------------------------------------


class TestTextMode:
    def test_text_mode_values(self) -> None:
        assert TextMode.TEXT == "text"
        assert TextMode.PASSWORD == "password"

    def test_text_mode_is_str(self) -> None:
        assert isinstance(TextMode.TEXT, str)
        assert isinstance(TextMode.PASSWORD, str)


# ---------------------------------------------------------------------------
# TextConfig validation
# ---------------------------------------------------------------------------


class TestTextConfig:
    def test_basic_config_creation(self) -> None:
        cfg = TextConfig(servent_id="msg", name="Message")
        # entity_type is forced to "text" by __post_init__
        assert str(cfg.entity_type) == "text"
        assert cfg.name == "Message"
        assert cfg.min_length is None
        assert cfg.max_length is None
        assert cfg.pattern is None
        assert cfg.mode == "text"

    def test_config_with_all_fields(self) -> None:
        cfg = TextConfig(
            servent_id="msg",
            name="Message",
            mode="password",
            min_length=1,
            max_length=100,
            pattern=r"\w+",
            default_state="hello",
        )
        assert cfg.mode == "password"
        assert cfg.min_length == 1
        assert cfg.max_length == 100
        assert cfg.pattern == r"\w+"
        assert cfg.default_state == "hello"

    def test_negative_min_length_raises(self) -> None:
        with pytest.raises(ValueError, match="min_length must be >= 0"):
            TextConfig(servent_id="x", name="X", min_length=-1)

    def test_max_length_less_than_one_raises(self) -> None:
        with pytest.raises(ValueError, match="max_length must be >= 1"):
            TextConfig(servent_id="x", name="X", max_length=0)

    def test_min_greater_than_max_raises(self) -> None:
        with pytest.raises(ValueError, match=r"min_length .* must be <= max_length"):
            TextConfig(servent_id="x", name="X", min_length=10, max_length=5)

    def test_equal_min_max_is_valid(self) -> None:
        cfg = TextConfig(servent_id="x", name="X", min_length=5, max_length=5)
        assert cfg.min_length == 5
        assert cfg.max_length == 5

    def test_zero_min_length_is_valid(self) -> None:
        cfg = TextConfig(servent_id="x", name="X", min_length=0)
        assert cfg.min_length == 0

    def test_entity_type_forced_to_text_string(self) -> None:
        """entity_type is always 'text' regardless of construction order."""
        cfg = TextConfig(servent_id="x", name="X")
        assert str(cfg.entity_type) == "text"

    def test_mode_text_mode_enum_accepted(self) -> None:
        cfg = TextConfig(servent_id="x", name="X", mode=TextMode.PASSWORD)
        assert cfg.mode == "password"


# ---------------------------------------------------------------------------
# create_text config wiring
# ---------------------------------------------------------------------------


class TestCreateTextConfigWiring:
    async def test_create_text_calls_create_entity(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_away_msg"]
        mock_callbacks.listen_state.return_value = ["cb_id"]

        entity = await plugin.create_text(
            servent_id="away_msg",
            name="Away Message",
        )

        mock_hass.services.servents.create_entity.assert_called_once()
        assert isinstance(entity, ServEntText)

    async def test_create_text_returns_servent_text(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]

        entity = await plugin.create_text(
            servent_id="msg",
            name="Message",
        )

        assert isinstance(entity, ServEntText)

    async def test_create_text_config_fields_passed_to_service(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_wifi"]

        await plugin.create_text(
            servent_id="wifi_pw",
            name="WiFi Password",
            mode=TextMode.PASSWORD,
            min_length=8,
            max_length=64,
            pattern=r"[\w!@#$%]+",
            default_state="changeme",
        )

        call_args = mock_hass.services.servents.create_entity.call_args
        entities_list: list[dict[str, Any]] = call_args.kwargs["entities"]
        assert len(entities_list) == 1
        cfg_dict = entities_list[0]

        assert cfg_dict["entity_type"] == "text"
        assert cfg_dict["name"] == "WiFi Password"
        assert cfg_dict["mode"] == "password"
        assert cfg_dict["min_length"] == 8
        assert cfg_dict["max_length"] == 64
        assert cfg_dict["pattern"] == r"[\w!@#$%]+"
        assert cfg_dict["default_state"] == "changeme"

    async def test_create_text_without_on_change_does_not_call_listen_state(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]

        await plugin.create_text(servent_id="msg", name="Message")

        mock_callbacks.listen_state.assert_not_called()

    async def test_create_text_with_on_change_calls_listen_state(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]
        mock_callbacks.listen_state.return_value = ["cb_id_123"]

        async def on_change(new: str | None, old: str | None) -> None:
            pass

        await plugin.create_text(servent_id="msg", name="Message", on_change=on_change)

        mock_callbacks.listen_state.assert_called_once()

    async def test_create_text_registers_in_inventory(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]

        await plugin.create_text(servent_id="msg", name="Away Message")

        entities = plugin.list_entities()
        assert len(entities) == 1
        entry = entities[0]
        assert entry["servent_id"] == "test_app-msg"
        assert entry["name"] == "Away Message"
        assert entry["entity_type"] == "text"


# ---------------------------------------------------------------------------
# ServEntText.get_state() typed parsing
# ---------------------------------------------------------------------------


class TestServEntTextGetState:
    def _make_text_entity(self, mock_hass: MagicMock, servent_id: str = "test_app-msg") -> ServEntText:
        config = TextConfig(servent_id=servent_id, name="Message")
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntText(mock_hass, servent_id, config, device_config)

    def test_get_state_returns_str_for_normal_value(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_text_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]
        mock_full_state = MagicMock()
        mock_full_state.state = "Be back soon"
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result == "Be back soon"
        assert isinstance(result, str)

    def test_get_state_returns_none_for_unknown(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_text_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]
        mock_full_state = MagicMock()
        mock_full_state.state = "unknown"
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result is None

    def test_get_state_returns_none_when_entity_not_found(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_text_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = []

        result = entity.get_state()
        assert result is None

    def test_get_state_returns_empty_str_for_empty_value(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_text_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]
        mock_full_state = MagicMock()
        mock_full_state.state = ""
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result == ""

    def test_get_state_converts_non_str_to_str(self) -> None:
        """get_state should coerce non-string values to str."""
        mock_hass = MagicMock()
        entity = self._make_text_entity(mock_hass)

        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]
        mock_full_state = MagicMock()
        mock_full_state.state = 42  # unusual but defensive
        mock_hass.get_full_state.return_value = mock_full_state

        result = entity.get_state()
        assert result == "42"


# ---------------------------------------------------------------------------
# ServEntText.set_to() validation
# ---------------------------------------------------------------------------


class TestServEntTextSetTo:
    def _make_text_entity(
        self,
        mock_hass: MagicMock,
        *,
        min_length: int | None = None,
        max_length: int | None = None,
        pattern: str | None = None,
    ) -> ServEntText:
        config = TextConfig(
            servent_id="test_app-msg",
            name="Message",
            min_length=min_length,
            max_length=max_length,
            pattern=pattern,
        )
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntText(mock_hass, "test_app-msg", config, device_config)

    async def test_set_to_calls_update_state(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_text_entity(mock_hass)

        await entity.set_to("Hello World")

        mock_hass.services.servents.update_state.assert_called_once()
        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["state"] == "Hello World"
        assert call_kwargs["available"] is True

    async def test_set_to_non_str_raises_type_error(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_text_entity(mock_hass)

        with pytest.raises(TypeError, match="expects a str"):
            await entity.set_to(123)  # type: ignore[arg-type]

    async def test_set_to_below_min_length_raises(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_text_entity(mock_hass, min_length=5)

        with pytest.raises(ValueError, match="below minimum"):
            await entity.set_to("hi")

    async def test_set_to_above_max_length_raises(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_text_entity(mock_hass, max_length=5)

        with pytest.raises(ValueError, match="exceeds maximum"):
            await entity.set_to("hello world")

    async def test_set_to_at_exact_min_length_succeeds(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_text_entity(mock_hass, min_length=3)

        await entity.set_to("abc")  # exactly 3 chars

        mock_hass.services.servents.update_state.assert_called_once()

    async def test_set_to_at_exact_max_length_succeeds(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_text_entity(mock_hass, max_length=5)

        await entity.set_to("hello")  # exactly 5 chars

        mock_hass.services.servents.update_state.assert_called_once()

    async def test_set_to_pattern_mismatch_raises(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_text_entity(mock_hass, pattern=r"\d{4}")

        with pytest.raises(ValueError, match="does not match pattern"):
            await entity.set_to("abcd")  # letters, not digits

    async def test_set_to_pattern_match_succeeds(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_text_entity(mock_hass, pattern=r"\d{4}")

        await entity.set_to("1234")

        mock_hass.services.servents.update_state.assert_called_once()

    async def test_set_to_empty_string_no_constraints_succeeds(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_text_entity(mock_hass)

        await entity.set_to("")

        mock_hass.services.servents.update_state.assert_called_once()

    async def test_set_to_restores_availability(self) -> None:
        """set_to should pass available=True to clear any unavailable flag."""
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_text_entity(mock_hass)
        entity._is_unavailable = True

        await entity.set_to("hello")

        call_kwargs = mock_hass.services.servents.update_state.call_args.kwargs
        assert call_kwargs["available"] is True
        assert not entity.is_unavailable()


# ---------------------------------------------------------------------------
# on_change typed str callbacks
# ---------------------------------------------------------------------------


class TestServEntTextOnChange:
    async def test_on_change_callback_receives_str_values(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]

        captured_callback: Any = None

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["text_cb_123"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        received: list[tuple[Any, Any]] = []

        async def on_changed(new: str | None, old: str | None) -> None:
            received.append((new, old))

        await plugin.create_text(
            servent_id="msg",
            name="Away Message",
            on_change=on_changed,
        )

        assert captured_callback is not None

        # Simulate a HA state change
        await _invoke_as_listen_state_would(captured_callback, old="Be back soon", new="Away until Monday")

        assert len(received) == 1
        new_val, old_val = received[0]
        assert new_val == "Away until Monday"
        assert old_val == "Be back soon"
        assert isinstance(new_val, str)
        assert isinstance(old_val, str)

    async def test_on_change_callback_receives_none_for_unknown_old(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]

        captured_callback: Any = None

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["text_cb_456"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        received: list[tuple[Any, Any]] = []

        async def on_changed(new: str | None, old: str | None) -> None:
            received.append((new, old))

        await plugin.create_text(
            servent_id="msg",
            name="Away Message",
            on_change=on_changed,
        )

        # Simulate first change after creation — old is None
        await _invoke_as_listen_state_would(captured_callback, old=None, new="Hello")

        assert len(received) == 1
        new_val, old_val = received[0]
        assert new_val == "Hello"
        assert old_val is None

    async def test_on_change_callback_receives_none_for_unknown_new(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]

        captured_callback: Any = None

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["text_cb_789"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        received: list[tuple[Any, Any]] = []

        async def on_changed(new: str | None, old: str | None) -> None:
            received.append((new, old))

        await plugin.create_text(
            servent_id="msg",
            name="Message",
            on_change=on_changed,
        )

        await _invoke_as_listen_state_would(captured_callback, old="old value", new="unknown")

        assert len(received) == 1
        new_val, old_val = received[0]
        assert new_val is None
        assert old_val == "old value"

    async def test_on_change_sync_callback_accepted(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]

        captured_callback: Any = None

        def capture_listen_state(entity_id: Any, callback: Any, **kwargs: Any) -> list[str]:
            nonlocal captured_callback
            captured_callback = callback
            return ["text_cb_sync"]

        mock_callbacks.listen_state.side_effect = capture_listen_state

        received: list[str] = []

        def sync_on_changed(new: str | None, old: str | None) -> None:
            if new is not None:
                received.append(new)

        await plugin.create_text(
            servent_id="msg",
            name="Message",
            on_change=sync_on_changed,
        )

        await _invoke_as_listen_state_would(captured_callback, old="prev", new="next")

        assert received == ["next"]


# ---------------------------------------------------------------------------
# Inventory registration
# ---------------------------------------------------------------------------


class TestServEntTextInventory:
    async def test_text_entity_appears_in_list_entities(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_note"]

        await plugin.create_text(servent_id="note", name="Notes")

        entities = plugin.list_entities()
        assert len(entities) == 1
        assert entities[0]["servent_id"] == "test_app-note"
        assert entities[0]["name"] == "Notes"
        assert entities[0]["entity_type"] == "text"

    async def test_text_entity_in_get_owned_entities(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]

        entity = await plugin.create_text(servent_id="msg", name="Message")

        owned = plugin.get_owned_entities()
        assert entity in owned

    async def test_multiple_entities_tracked(self) -> None:
        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()

        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_x"]

        await plugin.create_text(servent_id="msg1", name="Message 1")
        await plugin.create_text(servent_id="msg2", name="Message 2")

        entities = plugin.list_entities()
        assert len(entities) == 2
        servent_ids = {e["servent_id"] for e in entities}
        assert "test_app-msg1" in servent_ids
        assert "test_app-msg2" in servent_ids


# ---------------------------------------------------------------------------
# Availability inheritance
# ---------------------------------------------------------------------------


class TestServEntTextAvailability:
    def _make_entity(self, mock_hass: MagicMock) -> ServEntText:
        config = TextConfig(servent_id="test_app-msg", name="Message")
        device_config = MagicMock()
        device_config.device_id = "test_app"
        return ServEntText(mock_hass, "test_app-msg", config, device_config)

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

    async def test_set_to_clears_unavailable_flag(self) -> None:
        mock_hass = MagicMock()
        mock_hass.services.servents.update_state = AsyncMock()
        entity = self._make_entity(mock_hass)
        entity._is_unavailable = True

        await entity.set_to("back online")

        assert not entity.is_unavailable()

    def test_auto_unavailable_defaults_to_true(self) -> None:
        mock_hass = MagicMock()
        entity = self._make_entity(mock_hass)
        assert entity.auto_unavailable is True

    async def test_auto_unavailable_set_by_creation_config(self) -> None:
        from domovoy.plugins.servents import ExtraConfig

        plugin, mock_hass, mock_callbacks, _ = _make_servents_plugin()
        mock_hass.services.servents.create_entity = AsyncMock()
        mock_hass.get_entity_id_by_attribute.return_value = ["text.test_app_msg"]

        creation_config = ExtraConfig(auto_unavailable=False)
        entity = await plugin.create_text(
            servent_id="msg",
            name="Message",
            creation_config=creation_config,
        )

        assert entity.auto_unavailable is False
