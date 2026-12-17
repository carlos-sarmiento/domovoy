"""Event entity support for ServEnts.

``EventConfig`` and ``EventEntityType`` are held here — alongside the Domovoy
plugin — until the servents-data-model package gains an ``EVENT`` entity type
and a matching ``EventConfig`` class (target: >=0.10.0).  Matching component
and data-model support lives in the ServEnts component and servents-data-model
package.

The ``EventEntityType`` StrEnum follows the same cross-repo staging pattern as
``ControllableEntityType`` in ``controllable.py``, ``TextEntityType`` in
``text.py``, and the date/time enums in ``datetime_entities.py``.

Wire format summary
-------------------
- ``event`` entities are **stateless**: the HA state is the ISO-8601 timestamp
  of the last trigger event.  The ``event_type`` and any extra ``attributes``
  supplied to :meth:`ServEntEvent.trigger` travel as HA *attributes*.
- Domovoy calls ``servents.trigger_event`` (a dedicated service on the
  component) rather than ``servents.update_state``, because the HA ``event``
  platform requires :func:`async_trigger_event` — a dedicated internal method
  that advances the state timestamp and appends to the recorder history.
- ``event_types`` is declared in the config and enforced client-side in
  :meth:`ServEntEvent.trigger` before the service call.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from serde import serde
from servents.data_model.entity_configs import EntityConfig


class EventEntityType(StrEnum):
    """Wire entity-type value for the HA ``event`` platform.

    Destined for ``servents.data_model.entity_types.EntityType`` once the
    data-model package ships it.  Lives here until that release.
    """

    EVENT = "event"


@serde
@dataclass(kw_only=True)
class EventConfig(EntityConfig):
    """Configuration for an ``event`` platform entity.

    Passed to the ``servents.create_entity`` service as part of the standard
    entity-config dict.  The component must have an ``event`` platform
    registered for this to create a live HA entity.

    Fields:
        event_types: The allowed event type strings (e.g. ``["pressed",
            "held"]``).  Must be non-empty.  Domovoy enforces this list
            client-side in :meth:`ServEntEvent.trigger`; the component
            enforces it at the HA level via the native event platform
            ``event_types`` property.
        device_class: Optional ``EventDeviceClass`` string (e.g.
            ``"doorbell"``, ``"button"``, ``"motion"``).
    """

    entity_type: EventEntityType = EventEntityType.EVENT  # pyright: ignore[reportIncompatibleVariableOverride]

    event_types: list[str] = field(default_factory=list)
    device_class: str | None = None

    def __post_init__(self) -> None:
        if not self.event_types:
            msg = "EventConfig.event_types must be a non-empty list"
            raise ValueError(msg)

        if any(not isinstance(t, str) or not t.strip() for t in self.event_types):
            msg = "EventConfig.event_types must contain non-empty strings"
            raise ValueError(msg)


__all__ = ["EventConfig", "EventEntityType"]
