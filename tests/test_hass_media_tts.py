"""Tests for Media player and TTS announce helpers.

Covers:
- MediaHelper.announce(): basic tts.speak payload shape (golden test).
- MediaHelper.announce(): with volume — set_volume call before tts.speak.
- MediaHelper.announce(): with resume — snapshot before, restore after.
- MediaHelper.announce(): resume=True, snapshot/restore composition.
- MediaHelper.announce(): multiple targets passed as a list.
- MediaHelper.announce(): with language forwarded in options.
- MediaHelper.announce(): with extra options dict.
- MediaHelper.announce(): language merged with options when both provided.
- MediaHelper.announce(): no options key when neither language nor options set.
- MediaHelper.announce(): raises DomovoyHassNotEnabledError when HA disabled.
- MediaHelper.play(): play_media payload shape (golden test).
- MediaHelper.play(): resume playback (media_play) when no media_id.
- MediaHelper.play(): enqueue parameter forwarded.
- MediaHelper.play(): extra dict forwarded to service_data.
- MediaHelper.play(): raises ValueError when media_id given without media_type.
- MediaHelper.play(): raises DomovoyHassNotEnabledError when HA disabled.
- MediaHelper.pause(): media_pause payload shape (golden test).
- MediaHelper.pause(): multiple targets accepted.
- MediaHelper.pause(): raises DomovoyHassNotEnabledError when HA disabled.
- MediaHelper.set_volume(): volume_set payload shape (golden test).
- MediaHelper.set_volume(): single target wrapped in list.
- MediaHelper.set_volume(): multiple targets accepted.
- MediaHelper.set_volume(): raises DomovoyHassNotEnabledError when HA disabled.
- HassPlugin.media: always accessible, even when HA disabled.
- MediaHelper.announce(): restore called even when tts.speak raises.
- MediaHelper.announce(): snapshot scene_id uses domovoy_snapshot prefix.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.media import DEFAULT_TTS_ENGINE, MediaHelper


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _make_wrapper(*, status: AppStatus = AppStatus.RUNNING) -> AppWrapper:
    return AppWrapper(
        config=MagicMock(),
        app_name="test_app",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=status,
        logging_config_name="test",
        app_name_for_logs="TestApp.test_app",
    )


class _FakeHassCore:
    """Minimal HassCore stub for snapshot/restore tests (scene.create goes here)."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def entity_exists_in_cache(self, _entity_id: Any) -> bool:
        return True

    async def call_service(
        self,
        *,
        domain: str,
        service: str,
        service_data: dict[str, Any] | None = None,
        entity_id: Any = None,
        area_id: Any = None,
        floor_id: Any = None,
        device_id: Any = None,
        label_id: Any = None,
        return_response: bool = False,
    ) -> dict[str, Any] | None:
        self.calls.append(
            {
                "domain": domain,
                "service": service,
                "service_data": service_data,
                "entity_id": entity_id,
            }
        )
        return None

    async def get_service_definitions(self) -> dict[str, Any]:
        return {}

    def get_registry_areas(self) -> dict[str, Any]:
        return {}

    def get_registry_floors(self) -> dict[str, Any]:
        return {}

    def get_registry_devices(self) -> dict[str, Any]:
        return {}

    def get_registry_labels(self) -> dict[str, Any]:
        return {}

    def get_registry_entities(self) -> dict[Any, Any]:
        return {}

    def get_ha_core_config(self) -> Any:
        return None

    def get_state(self, entity_id: Any) -> Any:
        return None


def _make_hass_plugin() -> tuple[HassPlugin, _FakeHassCore, list[dict[str, Any]]]:
    """Return (plugin, hass_core, plugin_calls).

    plugin_calls captures every call routed through HassPlugin.call_service
    (i.e. the media helper calls), bypassing entity_id type validation.
    hass_core.calls captures scene.create that goes through HassCore.call_service
    during snapshot().
    """
    wrapper = _make_wrapper()
    hass_core = _FakeHassCore()
    plugin = HassPlugin("hass", wrapper, hass_core)  # type: ignore[arg-type]
    plugin._HassPlugin__hass = hass_core  # type: ignore[attr-defined]

    plugin_calls: list[dict[str, Any]] = []

    async def mock_call_service(service_name: str, **kwargs: Any) -> Any:
        parts = service_name.split(".", 1)
        plugin_calls.append(
            {
                "domain": parts[0] if len(parts) == 2 else service_name,
                "service": parts[1] if len(parts) == 2 else "",
                "kwargs": kwargs,
            }
        )
        # Delegate scene.create to hass_core so snapshot() works
        if service_name.startswith("scene.create"):
            await hass_core.call_service(
                domain="scene",
                service="create",
                service_data=kwargs,
            )
        return None

    plugin.call_service = mock_call_service  # type: ignore[method-assign]

    return plugin, hass_core, plugin_calls


def _make_disabled_hass_plugin() -> HassPlugin:
    """Return a HassPlugin with no HassCore (HA disabled)."""
    wrapper = _make_wrapper()
    plugin = HassPlugin("hass", wrapper, None)  # type: ignore[arg-type]
    plugin._HassPlugin__hass = None  # type: ignore[attr-defined]
    return plugin


# ---------------------------------------------------------------------------
# MediaHelper attribute access
# ---------------------------------------------------------------------------


class TestMediaHelperAccess:
    def test_media_attribute_exists_when_ha_enabled(self) -> None:
        """HassPlugin.media is always set when HA is enabled."""
        plugin, _, _ = _make_hass_plugin()
        assert isinstance(plugin.media, MediaHelper)

    def test_media_attribute_exists_when_ha_disabled(self) -> None:
        """HassPlugin.media is set even when HA is not configured."""
        plugin = _make_disabled_hass_plugin()
        assert isinstance(plugin.media, MediaHelper)


# ---------------------------------------------------------------------------
# MediaHelper.set_volume
# ---------------------------------------------------------------------------


class TestSetVolume:
    @pytest.mark.asyncio
    async def test_volume_set_payload_shape(self) -> None:
        """Golden test: set_volume calls media_player.volume_set with correct payload."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.set_volume("media_player.kitchen", 0.5)  # type: ignore[arg-type]

        assert len(plugin_calls) == 1
        call = plugin_calls[0]
        assert call["domain"] == "media_player"
        assert call["service"] == "volume_set"
        assert call["kwargs"]["volume_level"] == 0.5

    @pytest.mark.asyncio
    async def test_volume_set_single_target_wrapped_in_list(self) -> None:
        """set_volume wraps a single target into a list before calling the service."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.set_volume("media_player.kitchen", 0.3)  # type: ignore[arg-type]

        call = plugin_calls[0]
        # entity_id should be a list containing the single target
        assert call["kwargs"]["entity_id"] == ["media_player.kitchen"]

    @pytest.mark.asyncio
    async def test_volume_set_multiple_targets(self) -> None:
        """set_volume passes a list of targets directly."""
        plugin, _, plugin_calls = _make_hass_plugin()
        targets = ["media_player.kitchen", "media_player.living_room"]  # type: ignore[list-item]
        await plugin.media.set_volume(targets, 0.8)  # type: ignore[arg-type]

        call = plugin_calls[0]
        assert call["kwargs"]["entity_id"] == targets

    @pytest.mark.asyncio
    async def test_set_volume_raises_when_hass_disabled(self) -> None:
        """set_volume raises DomovoyHassNotEnabledError when HA is disabled."""
        plugin = _make_disabled_hass_plugin()
        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.media.set_volume("media_player.kitchen", 0.5)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# MediaHelper.pause
# ---------------------------------------------------------------------------


class TestPause:
    @pytest.mark.asyncio
    async def test_pause_payload_shape(self) -> None:
        """Golden test: pause() calls media_player.media_pause with entity_id."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.pause("media_player.kitchen")  # type: ignore[arg-type]

        assert len(plugin_calls) == 1
        call = plugin_calls[0]
        assert call["domain"] == "media_player"
        assert call["service"] == "media_pause"
        assert call["kwargs"]["entity_id"] == ["media_player.kitchen"]

    @pytest.mark.asyncio
    async def test_pause_multiple_targets(self) -> None:
        """pause() accepts a list of targets."""
        plugin, _, plugin_calls = _make_hass_plugin()
        targets = ["media_player.kitchen", "media_player.office"]  # type: ignore[list-item]
        await plugin.media.pause(targets)  # type: ignore[arg-type]

        call = plugin_calls[0]
        assert call["kwargs"]["entity_id"] == targets

    @pytest.mark.asyncio
    async def test_pause_raises_when_hass_disabled(self) -> None:
        """pause() raises DomovoyHassNotEnabledError when HA is disabled."""
        plugin = _make_disabled_hass_plugin()
        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.media.pause("media_player.kitchen")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# MediaHelper.play
# ---------------------------------------------------------------------------


class TestPlay:
    @pytest.mark.asyncio
    async def test_play_media_payload_shape(self) -> None:
        """Golden test: play() with media_id calls media_player.play_media."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.play(
            "media_player.kitchen",  # type: ignore[arg-type]
            media_id="https://example.com/track.mp3",
            media_type="music",
        )

        assert len(plugin_calls) == 1
        call = plugin_calls[0]
        assert call["domain"] == "media_player"
        assert call["service"] == "play_media"
        assert call["kwargs"]["media_content_id"] == "https://example.com/track.mp3"
        assert call["kwargs"]["media_content_type"] == "music"
        assert call["kwargs"]["entity_id"] == ["media_player.kitchen"]

    @pytest.mark.asyncio
    async def test_play_resume_payload_shape(self) -> None:
        """Golden test: play() without media_id calls media_player.media_play (resume)."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.play("media_player.kitchen")  # type: ignore[arg-type]

        assert len(plugin_calls) == 1
        call = plugin_calls[0]
        assert call["domain"] == "media_player"
        assert call["service"] == "media_play"
        assert call["kwargs"]["entity_id"] == ["media_player.kitchen"]

    @pytest.mark.asyncio
    async def test_play_with_enqueue(self) -> None:
        """play() forwards enqueue parameter to the service call."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.play(
            "media_player.kitchen",  # type: ignore[arg-type]
            media_id="https://example.com/track.mp3",
            media_type="music",
            enqueue="add",
        )

        call = plugin_calls[0]
        assert call["kwargs"]["enqueue"] == "add"

    @pytest.mark.asyncio
    async def test_play_with_extra(self) -> None:
        """play() forwards extra dict into service kwargs."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.play(
            "media_player.kitchen",  # type: ignore[arg-type]
            media_id="https://example.com/track.mp3",
            media_type="music",
            extra={"announce": True},
        )

        call = plugin_calls[0]
        assert call["kwargs"]["announce"] is True

    @pytest.mark.asyncio
    async def test_play_raises_value_error_without_media_type(self) -> None:
        """play() raises ValueError when media_id is given without media_type."""
        plugin, _, _ = _make_hass_plugin()
        with pytest.raises(ValueError, match="media_type is required"):
            await plugin.media.play(
                "media_player.kitchen",  # type: ignore[arg-type]
                media_id="https://example.com/track.mp3",
            )

    @pytest.mark.asyncio
    async def test_play_raises_when_hass_disabled(self) -> None:
        """play() raises DomovoyHassNotEnabledError when HA is disabled."""
        plugin = _make_disabled_hass_plugin()
        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.media.play("media_player.kitchen")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# MediaHelper.announce — basic tts.speak golden tests
# ---------------------------------------------------------------------------


class TestAnnounceBasic:
    @pytest.mark.asyncio
    async def test_basic_announce_payload_shape(self) -> None:
        """Golden test: announce() calls tts.speak with the correct payload."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.announce(
            "media_player.kitchen",  # type: ignore[arg-type]
            "Dinner is ready",
        )

        assert len(plugin_calls) == 1
        call = plugin_calls[0]
        assert call["domain"] == "tts"
        assert call["service"] == "speak"
        # entity_id is the TTS engine entity
        assert call["kwargs"]["entity_id"] == DEFAULT_TTS_ENGINE
        assert call["kwargs"]["message"] == "Dinner is ready"
        # Single target: passed as raw value (not wrapped in extra list)
        assert call["kwargs"]["media_player_entity_id"] == "media_player.kitchen"

    @pytest.mark.asyncio
    async def test_announce_multiple_targets(self) -> None:
        """announce() sends a list when multiple entities are provided."""
        plugin, _, plugin_calls = _make_hass_plugin()
        targets = ["media_player.kitchen", "media_player.office"]  # type: ignore[list-item]
        await plugin.media.announce(targets, "Alert!")  # type: ignore[arg-type]

        call = plugin_calls[0]
        assert call["kwargs"]["media_player_entity_id"] == targets

    @pytest.mark.asyncio
    async def test_announce_custom_tts_engine(self) -> None:
        """announce() uses the provided tts_engine for the service domain and name."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.announce(
            "media_player.kitchen",  # type: ignore[arg-type]
            "Hello",
            tts_engine="tts.google_en_com",
        )

        call = plugin_calls[0]
        assert call["domain"] == "tts"
        assert call["service"] == "speak"
        assert call["kwargs"]["entity_id"] == "tts.google_en_com"

    @pytest.mark.asyncio
    async def test_announce_with_language(self) -> None:
        """announce() forwards language into the options dict."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.announce(
            "media_player.kitchen",  # type: ignore[arg-type]
            "Hola",
            language="es",
        )

        call = plugin_calls[0]
        assert call["kwargs"]["options"] == {"language": "es"}

    @pytest.mark.asyncio
    async def test_announce_with_options(self) -> None:
        """announce() forwards extra options dict to tts.speak."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.announce(
            "media_player.kitchen",  # type: ignore[arg-type]
            "Hello",
            options={"voice": "female"},
        )

        call = plugin_calls[0]
        assert call["kwargs"]["options"] == {"voice": "female"}

    @pytest.mark.asyncio
    async def test_announce_language_merged_with_options(self) -> None:
        """announce() merges language into the options dict when both are provided."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.announce(
            "media_player.kitchen",  # type: ignore[arg-type]
            "Hi",
            language="fr",
            options={"voice": "male"},
        )

        call = plugin_calls[0]
        assert call["kwargs"]["options"] == {"voice": "male", "language": "fr"}

    @pytest.mark.asyncio
    async def test_announce_no_options_key_when_neither_set(self) -> None:
        """announce() omits the options key when neither language nor options is set."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.announce(
            "media_player.kitchen",  # type: ignore[arg-type]
            "Test",
        )

        call = plugin_calls[0]
        assert "options" not in call["kwargs"]

    @pytest.mark.asyncio
    async def test_announce_raises_when_hass_disabled(self) -> None:
        """announce() raises DomovoyHassNotEnabledError when HA is disabled."""
        plugin = _make_disabled_hass_plugin()
        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.media.announce(
                "media_player.kitchen",  # type: ignore[arg-type]
                "Test",
            )


# ---------------------------------------------------------------------------
# MediaHelper.announce — volume control
# ---------------------------------------------------------------------------


class TestAnnounceWithVolume:
    @pytest.mark.asyncio
    async def test_announce_with_volume_calls_set_volume_first(self) -> None:
        """announce(volume=0.6) sets volume BEFORE the tts.speak call."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.announce(
            "media_player.kitchen",  # type: ignore[arg-type]
            "Dinner",
            volume=0.6,
        )

        assert len(plugin_calls) == 2
        volume_call = plugin_calls[0]
        speak_call = plugin_calls[1]

        assert volume_call["domain"] == "media_player"
        assert volume_call["service"] == "volume_set"
        assert volume_call["kwargs"]["volume_level"] == 0.6

        assert speak_call["domain"] == "tts"
        assert speak_call["service"] == "speak"

    @pytest.mark.asyncio
    async def test_announce_without_volume_no_volume_call(self) -> None:
        """announce() without volume makes only one service call (tts.speak)."""
        plugin, _, plugin_calls = _make_hass_plugin()
        await plugin.media.announce(
            "media_player.kitchen",  # type: ignore[arg-type]
            "Test",
        )

        assert len(plugin_calls) == 1
        assert plugin_calls[0]["service"] == "speak"


# ---------------------------------------------------------------------------
# MediaHelper.announce — snapshot/restore (resume=True)
# ---------------------------------------------------------------------------


class TestAnnounceWithResume:
    @pytest.mark.asyncio
    async def test_announce_resume_snapshot_restore_order(self) -> None:
        """announce(resume=True): snapshot before TTS, restore after."""
        plugin, hass_core, plugin_calls = _make_hass_plugin()
        await plugin.media.announce(
            "media_player.kitchen",  # type: ignore[arg-type]
            "Test",
            resume=True,
        )

        # scene.create goes through hass_core (called by snapshot() internally)
        # scene.turn_on goes through plugin.call_service (called by SceneSnapshot.restore)
        # tts.speak goes through plugin.call_service

        # hass_core captured the scene.create
        assert len(hass_core.calls) == 1
        assert hass_core.calls[0]["service"] == "create"

        # plugin_calls: scene.create (delegated from mock) + tts.speak + scene.turn_on
        # Actually since mock_call_service delegates scene.create to hass_core,
        # plugin_calls has: scene.create, tts.speak, scene.turn_on (in that order)
        services = [(c["domain"], c["service"]) for c in plugin_calls]
        assert ("scene", "create") in services
        assert ("tts", "speak") in services
        assert ("scene", "turn_on") in services

        # Verify ordering: create < speak < turn_on
        create_idx = next(i for i, c in enumerate(plugin_calls) if c["service"] == "create")
        speak_idx = next(i for i, c in enumerate(plugin_calls) if c["service"] == "speak")
        turn_on_idx = next(i for i, c in enumerate(plugin_calls) if c["service"] == "turn_on")
        assert create_idx < speak_idx < turn_on_idx

    @pytest.mark.asyncio
    async def test_announce_resume_with_volume_full_flow(self) -> None:
        """announce(volume=0.5, resume=True): snapshot, volume, speak, restore."""
        plugin, hass_core, plugin_calls = _make_hass_plugin()
        await plugin.media.announce(
            "media_player.kitchen",  # type: ignore[arg-type]
            "Alert",
            volume=0.5,
            resume=True,
        )

        services = [c["service"] for c in plugin_calls]
        # snapshot create, then volume, then speak, then turn_on
        assert "create" in services
        assert "volume_set" in services
        assert "speak" in services
        assert "turn_on" in services

        create_idx = services.index("create")
        volume_idx = services.index("volume_set")
        speak_idx = services.index("speak")
        turn_on_idx = services.index("turn_on")
        assert create_idx < volume_idx < speak_idx < turn_on_idx

    @pytest.mark.asyncio
    async def test_announce_resume_false_no_snapshot(self) -> None:
        """announce(resume=False) makes no scene calls."""
        plugin, hass_core, plugin_calls = _make_hass_plugin()
        await plugin.media.announce(
            "media_player.kitchen",  # type: ignore[arg-type]
            "Test",
            resume=False,
        )

        # Only tts.speak
        assert len(plugin_calls) == 1
        assert plugin_calls[0]["service"] == "speak"
        assert len(hass_core.calls) == 0

    @pytest.mark.asyncio
    async def test_announce_restore_called_even_when_speak_raises(self) -> None:
        """announce(resume=True) restores snapshot even when tts.speak fails."""
        plugin, hass_core, _ = _make_hass_plugin()

        all_calls: list[dict[str, Any]] = []

        async def failing_call_service(service_name: str, **kwargs: Any) -> Any:
            parts = service_name.split(".", 1)
            all_calls.append(
                {
                    "domain": parts[0],
                    "service": parts[1] if len(parts) > 1 else "",
                    "kwargs": kwargs,
                }
            )
            if service_name == "tts.speak":
                msg = "TTS engine unavailable"
                raise RuntimeError(msg)
            # Delegate scene.create to hass_core
            if service_name == "scene.create":
                await hass_core.call_service(
                    domain="scene",
                    service="create",
                    service_data=kwargs,
                )
            return None

        plugin.call_service = failing_call_service  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="TTS engine unavailable"):
            await plugin.media.announce(
                "media_player.kitchen",  # type: ignore[arg-type]
                "Test",
                resume=True,
            )

        # Must have restore call despite the exception
        services = [(c["domain"], c["service"]) for c in all_calls]
        assert ("scene", "create") in services
        assert ("tts", "speak") in services
        assert ("scene", "turn_on") in services

    @pytest.mark.asyncio
    async def test_announce_snapshot_scene_id_prefix(self) -> None:
        """announce(resume=True) creates a scene with the domovoy_snapshot_ prefix."""
        plugin, hass_core, _ = _make_hass_plugin()
        await plugin.media.announce(
            "media_player.kitchen",  # type: ignore[arg-type]
            "Test",
            resume=True,
        )

        # hass_core captured the scene.create call. scene.create takes the bare
        # object_id (HA prepends "scene." itself) — see the scene.create regression fix.
        create_call = hass_core.calls[0]
        scene_id = create_call["service_data"]["scene_id"]
        assert scene_id.startswith("domovoy_snapshot_")
        assert not scene_id.startswith("scene.")
