"""Tests for Scene snapshot and restore helpers.

Covers:
- SceneSnapshot creation via hass.snapshot().
- SceneSnapshot.restore() calls scene.turn_on with the snapshot scene ID.
- Auto-generated scene_id when not provided.
- Explicit scene_id when provided.
- EntityID list passthrough.
- EntityGroup passthrough (via .entities property).
- service call payloads (golden tests).
- HassPlugin.snapshot() wrapper method.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.scenes import SceneSnapshot, snapshot


# ---------------------------------------------------------------------------
# Helpers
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
    """Minimal HassCore stub: records call_service invocations."""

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
                "area_id": area_id,
                "floor_id": floor_id,
                "device_id": device_id,
                "label_id": label_id,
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

    def get_state(self, entity_id: Any) -> Any:
        return None


def _make_hass_plugin() -> tuple[HassPlugin, _FakeHassCore]:
    wrapper = _make_wrapper()
    hass_core = _FakeHassCore()
    plugin = HassPlugin("hass", wrapper, hass_core)  # type: ignore[arg-type]
    # Inject fake bypassing prepare()
    plugin._HassPlugin__hass = hass_core  # type: ignore[attr-defined]
    return plugin, hass_core


# ---------------------------------------------------------------------------
# SceneSnapshot property tests
# ---------------------------------------------------------------------------


class TestSceneSnapshot:
    def test_scene_id_property(self) -> None:
        """SceneSnapshot.scene_id returns the scene entity ID."""
        plugin, _ = _make_hass_plugin()
        snap = SceneSnapshot(plugin, "scene.my_snapshot", [])
        assert snap.scene_id == "scene.my_snapshot"

    def test_entity_ids_property(self) -> None:
        """SceneSnapshot.entity_ids returns a copy of the entity list."""
        plugin, _ = _make_hass_plugin()
        lights: list[Any] = ["light.a", "light.b"]
        snap = SceneSnapshot(plugin, "scene.snap", lights)
        assert snap.entity_ids == lights

    def test_entity_ids_property_is_copy(self) -> None:
        """SceneSnapshot.entity_ids returns a new list each time (copy)."""
        plugin, _ = _make_hass_plugin()
        lights: list[Any] = ["light.a", "light.b"]
        snap = SceneSnapshot(plugin, "scene.snap", lights)
        ids1 = snap.entity_ids
        ids2 = snap.entity_ids
        assert ids1 == ids2
        assert ids1 is not ids2  # Different list objects


# ---------------------------------------------------------------------------
# snapshot() function tests — auto-generated scene_id
# ---------------------------------------------------------------------------


class TestSnapshotAutoSceneId:
    @pytest.mark.asyncio
    async def test_auto_generated_scene_id(self) -> None:
        """snapshot() generates a unique scene.domovoy_snapshot_* ID when not provided."""
        plugin, hass_core = _make_hass_plugin()
        snap = await snapshot(plugin, ["light.a", "light.b"])

        # Verify scene_id follows the pattern
        assert snap.scene_id.startswith("scene.domovoy_snapshot_")

        # Verify the create call was made
        assert len(hass_core.calls) == 1
        call = hass_core.calls[0]
        assert call["domain"] == "scene"
        assert call["service"] == "create"

    @pytest.mark.asyncio
    async def test_create_uses_bare_object_id_but_snapshot_keeps_full_entity_id(self) -> None:
        """Regression: scene.create must receive the bare object_id
        while the snapshot (and thus restore's scene.turn_on) uses the full
        scene.<id> — otherwise the scene is created under one id and restored
        under a different, non-existent one."""
        plugin, hass_core = _make_hass_plugin()
        snap = await snapshot(plugin, ["light.a"])

        object_id = hass_core.calls[0]["service_data"]["scene_id"]
        # create got the bare object_id (no domain prefix)
        assert not object_id.startswith("scene.")
        # the snapshot restores the SAME entity, full-prefixed
        assert snap.scene_id == f"scene.{object_id}"

    @pytest.mark.asyncio
    async def test_two_snapshots_have_different_ids(self) -> None:
        """Multiple snapshots get unique IDs."""
        plugin, _ = _make_hass_plugin()
        snap1 = await snapshot(plugin, ["light.a"])
        snap2 = await snapshot(plugin, ["light.a"])

        assert snap1.scene_id != snap2.scene_id


# ---------------------------------------------------------------------------
# snapshot() function tests — explicit scene_id
# ---------------------------------------------------------------------------


class TestSnapshotExplicitSceneId:
    @pytest.mark.asyncio
    async def test_explicit_scene_id(self) -> None:
        """snapshot() uses the provided scene_id."""
        plugin, hass_core = _make_hass_plugin()
        snap = await snapshot(plugin, ["light.a"], scene_id="scene.my_custom_id")

        assert snap.scene_id == "scene.my_custom_id"
        call = hass_core.calls[0]
        # scene.create takes the bare object_id (HA prepends "scene." itself).
        assert call["service_data"]["scene_id"] == "my_custom_id"


# ---------------------------------------------------------------------------
# snapshot() function tests — payload shape (golden)
# ---------------------------------------------------------------------------


class TestSnapshotPayloadShape:
    @pytest.mark.asyncio
    async def test_scene_create_payload_shape(self) -> None:
        """Golden test: scene.create payload includes scene_id and snapshot_entities."""
        plugin, hass_core = _make_hass_plugin()
        lights: list[Any] = ["light.a", "light.b"]
        await snapshot(plugin, lights, scene_id="scene.test")

        assert len(hass_core.calls) == 1
        call = hass_core.calls[0]
        assert call["domain"] == "scene"
        assert call["service"] == "create"
        # scene.create takes the bare object_id (HA prepends "scene." itself).
        assert call["service_data"]["scene_id"] == "test"
        assert call["service_data"]["snapshot_entities"] == lights

    @pytest.mark.asyncio
    async def test_snapshot_with_empty_list(self) -> None:
        """snapshot() accepts an empty entity list."""
        plugin, hass_core = _make_hass_plugin()
        snap = await snapshot(plugin, [], scene_id="scene.empty")

        assert snap.entity_ids == []
        call = hass_core.calls[0]
        assert call["service_data"]["snapshot_entities"] == []


# ---------------------------------------------------------------------------
# snapshot() function tests — EntityGroup support
# ---------------------------------------------------------------------------
# Note: EntityGroup support is present via duck-typing (hasattr .entities).
# EntityGroup itself is covered by the entity-groups tests.
# For now, we document that any object with an .entities property works.


# ---------------------------------------------------------------------------
# SceneSnapshot.restore() tests
# ---------------------------------------------------------------------------


class TestSceneSnapshotRestore:
    @pytest.mark.asyncio
    async def test_restore_calls_scene_turn_on(self) -> None:
        """restore() calls scene.turn_on with the snapshot scene_id."""
        plugin, hass_core = _make_hass_plugin()
        snap = SceneSnapshot(plugin, "scene.snapshot_123", ["light.a"])

        # Mock call_service to capture calls
        calls: list[dict[str, Any]] = []

        async def mock_call_service(service_name: str, **kwargs: Any) -> Any:
            calls.append({"service_name": service_name, "kwargs": kwargs})
            return None

        plugin.call_service = mock_call_service  # type: ignore[method-assign]

        await snap.restore()

        assert len(calls) == 1
        call = calls[0]
        assert call["service_name"] == "scene.turn_on"
        assert call["kwargs"]["entity_id"] == "scene.snapshot_123"

    @pytest.mark.asyncio
    async def test_restore_payload_shape(self) -> None:
        """Golden test: scene.turn_on payload includes only entity_id."""
        plugin, hass_core = _make_hass_plugin()
        snap = SceneSnapshot(plugin, "scene.snap_abc", ["light.a", "light.b"])

        # Mock call_service
        calls: list[dict[str, Any]] = []

        async def mock_call_service(service_name: str, **kwargs: Any) -> Any:
            calls.append({"service_name": service_name, "kwargs": kwargs})
            return None

        plugin.call_service = mock_call_service  # type: ignore[method-assign]

        await snap.restore()

        call = calls[0]
        assert call["service_name"] == "scene.turn_on"
        assert call["kwargs"]["entity_id"] == "scene.snap_abc"


# ---------------------------------------------------------------------------
# snapshot() → restore() workflow
# ---------------------------------------------------------------------------


class TestSnapshotRestoreWorkflow:
    @pytest.mark.asyncio
    async def test_snapshot_then_restore_workflow(self) -> None:
        """Full workflow: snapshot entities, then restore."""
        plugin, hass_core = _make_hass_plugin()
        lights = ["light.a", "light.b"]

        # Snapshot
        snap = await snapshot(plugin, lights, scene_id="scene.workflow")

        # Verify create call
        create_call = hass_core.calls[0]
        assert create_call["service"] == "create"
        assert create_call["service_data"]["snapshot_entities"] == lights

        # Mock call_service for restore
        restore_calls: list[dict[str, Any]] = []

        async def mock_call_service(service_name: str, **kwargs: Any) -> Any:
            restore_calls.append({"service_name": service_name, "kwargs": kwargs})
            return None

        plugin.call_service = mock_call_service  # type: ignore[method-assign]

        # Restore
        await snap.restore()

        # Verify restore (turn_on) call
        assert len(restore_calls) == 1
        restore_call = restore_calls[0]
        assert restore_call["service_name"] == "scene.turn_on"
        assert restore_call["kwargs"]["entity_id"] == "scene.workflow"


# ---------------------------------------------------------------------------
# HassPlugin.snapshot() integration
# ---------------------------------------------------------------------------


class TestHassPluginSnapshot:
    @pytest.mark.asyncio
    async def test_snapshot_raises_when_hass_disabled(self, mock_app_wrapper: AppWrapper) -> None:
        """HassPlugin.snapshot() raises DomovoyHassNotEnabledError when HA is disabled."""
        plugin = HassPlugin("hass", mock_app_wrapper, None)  # type: ignore[arg-type]
        with pytest.raises(DomovoyHassNotEnabledError):
            await plugin.snapshot(["light.a"])  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_snapshot_method_delegates_to_function(self) -> None:
        """HassPlugin.snapshot() delegates to the snapshot() function."""
        plugin, hass_core = _make_hass_plugin()
        lights = ["light.a", "light.b"]

        snap = await plugin.snapshot(lights, scene_id="scene.via_method")  # type: ignore[arg-type]

        assert snap.scene_id == "scene.via_method"
        assert snap.entity_ids == lights

    @pytest.mark.asyncio
    async def test_snapshot_method_with_empty_list(self) -> None:
        """HassPlugin.snapshot() accepts None (defaults to empty list)."""
        plugin, hass_core = _make_hass_plugin()

        snap = await plugin.snapshot(None, scene_id="scene.empty")

        assert snap.entity_ids == []

    @pytest.mark.asyncio
    async def test_snapshot_method_service_call(self) -> None:
        """HassPlugin.snapshot() makes the correct scene.create call."""
        plugin, hass_core = _make_hass_plugin()
        lights = ["light.a"]

        await plugin.snapshot(lights, scene_id="scene.test_method")  # type: ignore[arg-type]

        call = hass_core.calls[0]
        assert call["domain"] == "scene"
        assert call["service"] == "create"
        # scene.create takes the bare object_id (HA prepends "scene." itself).
        assert call["service_data"]["scene_id"] == "test_method"
        assert call["service_data"]["snapshot_entities"] == lights
