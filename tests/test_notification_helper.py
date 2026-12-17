"""Notification helper with targets and quiet-hours guards.

Tests the NotifyPlugin authoring sugar additions over basic notify:
- Named target routing (targets= parameter)
- Quiet-hours suppression for non-urgent messages (urgent= parameter)
- Condition guards (when= parameter)
- NotifyAction dataclass for mobile notification actions
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.core.app_infra import AppWrapper
from domovoy.core.configuration import NotifyConfig
from domovoy.core.services.http import HttpCore
from domovoy.core.services.notify import NotifyCore, Priority
from domovoy.plugins.notify import NotifyAction, NotifyPlugin

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def http_core() -> AsyncIterator[HttpCore]:
    core = HttpCore()
    try:
        yield core
    finally:
        await core.stop()


def _mock_app_wrapper(
    *,
    hass_enabled: bool = True,
) -> AppWrapper:
    """Create a minimal mock AppWrapper for testing.

    The real ``AppWrapper`` exposes a ``logger`` attribute (not ``log``) and
    ``get_plugin`` — the plugin's ``prepare()`` resolves the HassPlugin
    through it.
    """
    wrapper = MagicMock(spec=AppWrapper)
    wrapper.logger = MagicMock()
    # ``app_name`` is a dataclass instance attribute, so ``spec=`` does not
    # expose it; ``notify.send`` reads it to fill the hub event key.
    wrapper.app_name = "test_app"

    hass = MagicMock()
    hass.is_enabled = MagicMock(return_value=hass_enabled)
    # tts() delegates to media.announce, which must be awaitable.
    hass.media = MagicMock()
    hass.media.announce = AsyncMock()
    wrapper.get_plugin = MagicMock(return_value=hass)

    return wrapper


def _logger(wrapper: AppWrapper) -> MagicMock:
    """Return the wrapper's mocked logger with MagicMock typing for assertions."""
    return cast("MagicMock", wrapper.logger)


def _make_notify_plugin(
    wrapper: AppWrapper,
    notify_core: NotifyCore,
) -> NotifyPlugin:
    plugin = NotifyPlugin("notify", wrapper, notify_core)
    plugin.prepare()
    return plugin


def _ntfy_config(*, default: str | None = "phone") -> NotifyConfig:
    return NotifyConfig(
        default=default,
        channels={
            "phone": {
                "type": "ntfy",
                "url": "https://ntfy.sh",
                "topic": "test-topic",
            },
            "mobile_carlos": {
                "type": "ntfy",
                "url": "https://ntfy.sh",
                "topic": "carlos-mobile",
            },
            "mobile_sarah": {
                "type": "ntfy",
                "url": "https://ntfy.sh",
                "topic": "sarah-mobile",
            },
        },
    )


# ---------------------------------------------------------------------------
# NotifyAction tests
# ---------------------------------------------------------------------------


class TestNotifyAction:
    """Tests for the NotifyAction dataclass."""

    def test_action_with_both_label_and_identifier(self) -> None:
        action = NotifyAction("Close it", "close_garage")
        assert action.label == "Close it"
        assert action.identifier == "close_garage"

    def test_action_with_label_only_defaults_identifier(self) -> None:
        action = NotifyAction("Close it")
        assert action.label == "Close it"
        assert action.identifier == "Close it"

    def test_action_is_frozen(self) -> None:
        action = NotifyAction("Close it", "close")
        with pytest.raises(AttributeError):
            action.label = "Different"  # type: ignore[misc]

    def test_multiple_actions_with_different_identifiers(self) -> None:
        actions = [
            NotifyAction("Close", "close_garage"),
            NotifyAction("Snooze 10m", "snooze_10"),
            NotifyAction("Ignore"),
        ]
        assert len(actions) == 3
        assert actions[0].identifier == "close_garage"
        assert actions[1].identifier == "snooze_10"
        assert actions[2].identifier == "Ignore"


# ---------------------------------------------------------------------------
# Basic send() enhancements
# ---------------------------------------------------------------------------


class TestBasicSend:
    """Test backward compatibility of the basic send() method."""

    async def test_send_without_new_parameters_still_works(
        self,
        http_core: HttpCore,
    ) -> None:
        """Ensure the basic send() API is not broken."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()

        plugin = _make_notify_plugin(wrapper, notify_core)

        # Mock the underlying send to avoid actual HTTP
        with patch.object(notify_core, "send", new_callable=AsyncMock) as mock_send:
            await plugin.send(
                "Test message",
                channel="phone",
                title="Test",
                priority=Priority.HIGH,
            )

            mock_send.assert_called_once()
            call_args = mock_send.call_args
            assert call_args[0][0] == "Test message"
            call_kwargs = call_args[1]
            assert call_kwargs["channel"] == "phone"
            assert call_kwargs["title"] == "Test"
            assert call_kwargs["priority"] == Priority.HIGH


# ---------------------------------------------------------------------------
# Target routing tests
# ---------------------------------------------------------------------------


class TestTargetRouting:
    """Tests for named target routing (targets= parameter)."""

    async def test_send_with_single_target_routes_to_channel(
        self,
        http_core: HttpCore,
    ) -> None:
        """Single target in targets= should route to matching channel."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()
        plugin = _make_notify_plugin(wrapper, notify_core)

        with patch.object(notify_core, "send", new_callable=AsyncMock) as mock_send:
            await plugin.send(
                "Message to Carlos",
                targets=["mobile_carlos"],
                title="Alert",
            )

            mock_send.assert_called_once()
            call_kwargs = mock_send.call_args[1]
            # First target becomes the channel
            assert call_kwargs["channel"] == "mobile_carlos"

    async def test_send_with_multiple_targets_uses_first(
        self,
        http_core: HttpCore,
    ) -> None:
        """Multiple targets should use first as channel (future: parallel)."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()
        plugin = _make_notify_plugin(wrapper, notify_core)

        with patch.object(notify_core, "send", new_callable=AsyncMock) as mock_send:
            await plugin.send(
                "Message",
                targets=["mobile_carlos", "mobile_sarah"],
            )

            mock_send.assert_called_once()
            call_kwargs = mock_send.call_args[1]
            # Uses first target for now
            assert call_kwargs["channel"] == "mobile_carlos"

    async def test_channel_and_targets_mutually_exclusive(
        self,
        http_core: HttpCore,
    ) -> None:
        """Providing both channel= and targets= should raise ValueError."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()
        plugin = _make_notify_plugin(wrapper, notify_core)

        with pytest.raises(ValueError, match="both 'channel=' and 'targets='"):
            await plugin.send(
                "Message",
                channel="phone",
                targets=["mobile_carlos"],
            )


# ---------------------------------------------------------------------------
# Urgent/Quiet-hours tests
# ---------------------------------------------------------------------------


class TestQuietHours:
    """Tests for urgent= parameter and quiet-hours suppression."""

    async def test_urgent_true_sends_regardless(
        self,
        http_core: HttpCore,
    ) -> None:
        """urgent=True should always send the notification."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()
        plugin = _make_notify_plugin(wrapper, notify_core)

        with patch.object(notify_core, "send", new_callable=AsyncMock) as mock_send:
            await plugin.send("Urgent message", urgent=True)

            # Should send
            mock_send.assert_called_once()

    async def test_urgent_false_with_no_quiet_hours_config_sends(
        self,
        http_core: HttpCore,
    ) -> None:
        """non-urgent with no quiet hours config should send (no hours defined)."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()
        plugin = _make_notify_plugin(wrapper, notify_core)

        with patch.object(notify_core, "send", new_callable=AsyncMock) as mock_send:
            await plugin.send("Non-urgent message", urgent=False)

            # Should send because no quiet hours configured
            mock_send.assert_called_once()

    async def test_logging_when_suppressed_by_quiet_hours(
        self,
        http_core: HttpCore,
    ) -> None:
        """When suppressed by quiet hours, should log debug message."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()
        plugin = _make_notify_plugin(wrapper, notify_core)

        with patch.object(notify_core, "send", new_callable=AsyncMock) as mock_send:
            # Patch quiet hours check to return False (inside quiet hours)
            with patch.object(plugin, "_check_quiet_hours", return_value=False):
                await plugin.send("Non-urgent message", urgent=False)

                # Should NOT send
                mock_send.assert_not_called()
                # Should log debug
                _logger(wrapper).debug.assert_called()


# ---------------------------------------------------------------------------
# Condition guard tests (when= parameter)
# ---------------------------------------------------------------------------


class TestConditionGuards:
    """Tests for when= condition guards (conditions integration)."""

    async def test_send_with_passing_condition_sends(
        self,
        http_core: HttpCore,
    ) -> None:
        """When condition passes, notification should send."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()
        plugin = _make_notify_plugin(wrapper, notify_core)

        from domovoy.plugins.callbacks.conditions import Predicate

        passing_condition = Predicate(lambda: True)

        with patch.object(notify_core, "send", new_callable=AsyncMock) as mock_send:
            await plugin.send("Message", when=passing_condition)

            # Should send
            mock_send.assert_called_once()

    async def test_send_with_failing_condition_suppresses(
        self,
        http_core: HttpCore,
    ) -> None:
        """When condition fails, notification should be suppressed."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()
        plugin = _make_notify_plugin(wrapper, notify_core)

        from domovoy.plugins.callbacks.conditions import Predicate

        failing_condition = Predicate(lambda: False)

        with patch.object(notify_core, "send", new_callable=AsyncMock) as mock_send:
            await plugin.send("Message", when=failing_condition)

            # Should NOT send
            mock_send.assert_not_called()
            _logger(wrapper).debug.assert_called()

    async def test_send_with_list_of_conditions_allof_semantics(
        self,
        http_core: HttpCore,
    ) -> None:
        """List of conditions should use AllOf semantics (all must pass)."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()
        plugin = _make_notify_plugin(wrapper, notify_core)

        from domovoy.plugins.callbacks.conditions import Predicate, AllOf

        cond1 = Predicate(lambda: True)
        cond2 = Predicate(lambda: True)

        with patch.object(notify_core, "send", new_callable=AsyncMock) as mock_send:
            await plugin.send("Message", when=[cond1, cond2])

            # Should send (all pass)
            mock_send.assert_called_once()

    async def test_send_with_failing_any_condition_in_list_suppresses(
        self,
        http_core: HttpCore,
    ) -> None:
        """If any condition in list fails, AllOf suppresses."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()
        plugin = _make_notify_plugin(wrapper, notify_core)

        from domovoy.plugins.callbacks.conditions import Predicate

        cond1 = Predicate(lambda: True)
        cond2 = Predicate(lambda: False)  # This one fails

        with patch.object(notify_core, "send", new_callable=AsyncMock) as mock_send:
            await plugin.send("Message", when=[cond1, cond2])

            # Should NOT send (one failed)
            mock_send.assert_not_called()


# ---------------------------------------------------------------------------
# TTS tests
# ---------------------------------------------------------------------------


class TestTts:
    """Tests for the new tts() authoring method."""

    async def test_tts_requires_hass_enabled(
        self,
        http_core: HttpCore,
    ) -> None:
        """tts() should raise RuntimeError when HA is not configured."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper(hass_enabled=False)
        plugin = _make_notify_plugin(wrapper, notify_core)

        with pytest.raises(RuntimeError, match="requires Home Assistant"):
            await plugin.tts("Hello", "media_player.kitchen")

    async def test_tts_with_hass_enabled_announces(
        self,
        http_core: HttpCore,
    ) -> None:
        """tts() with HA enabled delegates to hass.media.announce."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper(hass_enabled=True)
        plugin = _make_notify_plugin(wrapper, notify_core)

        await plugin.tts("Hello world", "media_player.kitchen", urgent=True)

        plugin._hass.media.announce.assert_awaited_once()  # type: ignore[union-attr]
        args = plugin._hass.media.announce.await_args  # type: ignore[union-attr]
        assert args[0][0] == "media_player.kitchen"
        assert args[0][1] == "Hello world"

    async def test_tts_with_failing_condition_suppresses(
        self,
        http_core: HttpCore,
    ) -> None:
        """tts() with failing condition should be suppressed (no announce)."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper(hass_enabled=True)
        plugin = _make_notify_plugin(wrapper, notify_core)

        from domovoy.plugins.callbacks.conditions import Predicate

        failing_condition = Predicate(lambda: False)

        await plugin.tts("Hello", "media_player.kitchen", when=failing_condition)

        # Should log debug (suppressed) and NOT announce.
        _logger(wrapper).debug.assert_called()
        plugin._hass.media.announce.assert_not_called()  # type: ignore[union-attr]

    async def test_tts_non_urgent_suppressed_by_quiet_hours(
        self,
        http_core: HttpCore,
    ) -> None:
        """tts() non-urgent should be suppressed by quiet hours (no announce)."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper(hass_enabled=True)
        plugin = _make_notify_plugin(wrapper, notify_core)

        with patch.object(plugin, "_check_quiet_hours", return_value=False):
            await plugin.tts("Hello", "media_player.kitchen", urgent=False)

            # Should log debug (suppressed) and NOT announce.
            _logger(wrapper).debug.assert_called()
            plugin._hass.media.announce.assert_not_called()  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# Combined parameter tests
# ---------------------------------------------------------------------------


class TestCombinedParameters:
    """Tests combining multiple new parameters."""

    async def test_targets_plus_urgent_plus_when(
        self,
        http_core: HttpCore,
    ) -> None:
        """Combine targets, urgent, and when parameters."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()
        plugin = _make_notify_plugin(wrapper, notify_core)

        from domovoy.plugins.callbacks.conditions import Predicate

        condition = Predicate(lambda: True)

        with patch.object(notify_core, "send", new_callable=AsyncMock) as mock_send:
            await plugin.send(
                "Combined test",
                targets=["mobile_carlos"],
                urgent=True,
                when=condition,
            )

            # All conditions pass, so should send
            mock_send.assert_called_once()
            call_kwargs = mock_send.call_args[1]
            assert call_kwargs["channel"] == "mobile_carlos"

    async def test_actions_raise_not_implemented(
        self,
        http_core: HttpCore,
    ) -> None:
        """Mobile action buttons aren't deliverable via config channels; send()
        must raise rather than silently drop them."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()
        plugin = _make_notify_plugin(wrapper, notify_core)

        with pytest.raises(NotImplementedError):
            await plugin.send("x", actions=[NotifyAction("OK")])

    async def test_failing_condition_overrides_urgent_true(
        self,
        http_core: HttpCore,
    ) -> None:
        """Even with urgent=True, failing condition should suppress."""
        notify_core = NotifyCore(_ntfy_config(), http_core)
        wrapper = _mock_app_wrapper()
        plugin = _make_notify_plugin(wrapper, notify_core)

        from domovoy.plugins.callbacks.conditions import Predicate

        failing_condition = Predicate(lambda: False)

        with patch.object(notify_core, "send", new_callable=AsyncMock) as mock_send:
            await plugin.send(
                "Message",
                urgent=True,
                when=failing_condition,
            )

            # Failing condition should suppress despite urgent=True
            mock_send.assert_not_called()
