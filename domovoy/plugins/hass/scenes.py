"""Scene snapshot and restore helpers.

Usage::

    # Capture current state of entities
    snapshot = await self.hass.snapshot([light_a, light_b, media_player])

    # Perform actions that change state
    await self.hass.services.light.turn_on(entity_id=[light_a, light_b], color_name="red")
    await self.run_alert()

    # Restore to captured state
    await snapshot.restore()

Thin sugar over Home Assistant's :meth:`~domovoy.plugins.hass.HassPlugin.call_service`
with ``scene.create`` (snapshot_entities) and ``scene.turn_on``. Scene snapshots are
ephemeral and live only in the HA state cache — they do not survive HA restarts.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from domovoy.plugins.hass import HassPlugin


class SceneSnapshot:
    """Ephemeral snapshot of entity states, restorable via HA scene services.

    Obtained via :meth:`~domovoy.plugins.hass.HassPlugin.snapshot`. The snapshot
    is stored in Home Assistant as a temporary scene with a generated ID. Calling
    :meth:`restore` replays that scene.

    Args:
        hass: The HassPlugin instance used for service calls.
        scene_id: The unique scene entity ID (e.g. ``"scene.snapshot_abc123"``).
            Auto-generated if not provided; the scene is auto-created on construction.
        entity_ids: The list of entity IDs that were snapshotted (for documentation).

    """

    def __init__(
        self,
        hass: HassPlugin,
        scene_id: str,
        entity_ids: Sequence[Any],
    ) -> None:
        self._hass = hass
        self._scene_id = scene_id
        self._entity_ids = list(entity_ids) if entity_ids else []

    @property
    def scene_id(self) -> str:
        """The Home Assistant scene entity ID for this snapshot."""
        return self._scene_id

    @property
    def entity_ids(self) -> list[Any]:
        """The entity IDs that were included in this snapshot."""
        return list(self._entity_ids)

    async def restore(self) -> None:
        """Restore all snapshotted entities to their captured state.

        Calls ``scene.turn_on`` on the snapshot scene in Home Assistant,
        which replays the captured state for each entity.

        Raises:
            DomovoyHassNotEnabledError: If Home Assistant is not configured.
            HassApiCommandError: If the service call fails.

        """
        await self._hass.call_service(
            "scene.turn_on",
            entity_id=self._scene_id,
        )


async def snapshot(
    hass: HassPlugin,
    entity_ids: Sequence[Any] | None = None,
    scene_id: str | None = None,
) -> SceneSnapshot:
    """Capture the current state of entities for later restore.

    Creates an ephemeral scene in Home Assistant containing the current
    state of the specified entities. Call :meth:`SceneSnapshot.restore`
    to reapply those states.

    Args:
        hass: The HassPlugin instance (usually ``self.hass``).
        entity_ids: Entities to snapshot. Can be a sequence of entity IDs (strings or EntityID objects)
            or EntityGroup (which implements ``entities`` property returning list).
        scene_id: Optional explicit scene entity ID. If omitted, a unique ID
            is auto-generated as ``scene.domovoy_snapshot_<uuid>``.

    Returns:
        A SceneSnapshot object. Call ``.restore()`` to replay the captured states.

    Raises:
        DomovoyHassNotEnabledError: If Home Assistant is not configured.
        HassApiCommandError: If the scene.create service call fails.

    Example::

        # Snapshot before making changes
        snapshot = await self.hass.snapshot([light_a, light_b])

        # Make changes
        await self.hass.services.light.turn_on(
            entity_id=[light_a, light_b], color_name="red"
        )
        await self.play_alert_sound()

        # Restore original state
        await snapshot.restore()

    """
    # Auto-generate scene ID if not provided
    if scene_id is None:
        generated_suffix = uuid.uuid4().hex[:8]
        scene_id = f"scene.domovoy_snapshot_{generated_suffix}"

    # HA's ``scene.create`` service takes a bare object_id in its ``scene_id``
    # field (it prepends ``scene.`` itself); ``scene.turn_on`` takes the full
    # ``scene.<object_id>`` entity_id. Normalize both from whatever the caller
    # passed so a snapshot is created and restored under the SAME id.
    object_id = scene_id.removeprefix("scene.")
    entity_id = f"scene.{object_id}"

    # Handle EntityGroup: extract entities property if present
    if entity_ids is None:
        entities_list: Any = []
    elif hasattr(entity_ids, "entities"):  # EntityGroup has .entities property
        entities_list = entity_ids.entities  # type: ignore[attr-defined]
    else:
        entities_list = entity_ids

    # Create the scene in HA (snapshot_entities captures current state).
    # NOTE: scene_id here is the bare object_id, NOT the full entity_id.
    await hass.call_service(
        "scene.create",
        scene_id=object_id,
        snapshot_entities=entities_list,
    )

    return SceneSnapshot(hass, entity_id, entities_list)
