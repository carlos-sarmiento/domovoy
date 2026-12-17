"""Text entity support for ServEnts.

``TextConfig`` and ``TextMode`` are held here — alongside the Domovoy plugin —
until the servents-data-model package gains a ``TEXT`` entity type and a
matching ``TextConfig`` class (target: >=0.8.0).  Matching component/data-model
support lives in the ServEnts component and servents-data-model package.

The ``TextEntityType`` StrEnum follows the same cross-repo staging pattern as
``ControllableEntityType`` in ``controllable.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from serde import serde
from servents.data_model.entity_configs import EntityConfig


class TextEntityType(StrEnum):
    """Wire entity-type value for the HA ``text`` platform.

    Destined for ``servents.data_model.entity_types.EntityType`` once the
    data-model package ships it.  Lives here until that release.
    """

    TEXT = "text"


class TextMode(StrEnum):
    """Display mode for a text entity in the Home Assistant UI."""

    TEXT = "text"
    PASSWORD = "password"  # noqa: S105 — UI mode label, not a hardcoded secret


@serde
@dataclass(kw_only=True)
class TextConfig(EntityConfig):
    """Configuration for a ``text`` platform entity.

    Passed to the ``servents.create_entity`` service as part of the standard
    entity-config dict.  The component must have a ``text`` platform registered
    for this to create a live HA entity.

    Fields:
        min_length: Minimum accepted string length (0 by default in HA).
        max_length: Maximum accepted string length (100 by default in HA).
        pattern: Optional regex pattern the value must match (HA validates on
            the UI side; Domovoy validates client-side in :meth:`ServEntText.set_to`).
        mode: ``"text"`` (plain input) or ``"password"`` (masked input in UI).
    """

    entity_type: TextEntityType = TextEntityType.TEXT  # pyright: ignore[reportIncompatibleVariableOverride]

    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None
    mode: str = "text"  # "text" or "password"; use TextMode enum at call sites

    def __post_init__(self) -> None:
        if self.min_length is not None and self.min_length < 0:
            msg = "TextConfig.min_length must be >= 0"
            raise ValueError(msg)

        if self.max_length is not None and self.max_length < 1:
            msg = "TextConfig.max_length must be >= 1"
            raise ValueError(msg)

        if self.min_length is not None and self.max_length is not None and self.min_length > self.max_length:
            msg = f"TextConfig.min_length ({self.min_length}) must be <= max_length ({self.max_length})"
            raise ValueError(msg)


__all__ = ["TextConfig", "TextEntityType", "TextMode"]
