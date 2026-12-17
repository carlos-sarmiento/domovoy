"""Date, time, and datetime input entity support for ServEnts.

``DateConfig``, ``TimeConfig``, and ``DatetimeConfig`` are held here —
alongside the Domovoy plugin — until the servents-data-model package gains
``DATE``, ``TIME``, and ``DATETIME`` entity types and matching config classes
(target: >=0.9.0).  Matching component/data-model support lives in the ServEnts
component and servents-data-model package.

The ``DateEntityType`` / ``TimeEntityType`` / ``DatetimeEntityType`` StrEnums
follow the same cross-repo staging pattern as ``ControllableEntityType`` in
``controllable.py`` and ``TextEntityType`` in ``text.py``.

Wire format summary
-------------------
- ``date`` entities: state is sent/received as ISO-8601 date string
  (``"YYYY-MM-DD"``).  ``ServEntDate.set_to()`` accepts ``datetime.date``;
  ``get_state()`` returns ``datetime.date | None``.
- ``time`` entities: state is sent/received as ``"HH:MM:SS"``.
  ``ServEntTime.set_to()`` accepts ``datetime.time``; ``get_state()`` returns
  ``datetime.time | None``.
- ``datetime`` entities: state is sent/received as ISO-8601 datetime string
  with timezone offset (``"YYYY-MM-DDTHH:MM:SS+HH:MM"``).
  ``ServEntDatetime.set_to()`` accepts a timezone-aware or naive
  ``datetime.datetime``; naive values are localised to the app's configured
  timezone via ``meta.get_config_tz()``.  ``get_state()`` always returns a
  timezone-aware ``datetime.datetime | None``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from serde import serde
from servents.data_model.entity_configs import EntityConfig


class DateEntityType(StrEnum):
    """Wire entity-type value for the HA ``date`` platform.

    Destined for ``servents.data_model.entity_types.EntityType`` once the
    data-model package ships it.  Lives here until that release.
    """

    DATE = "date"


class TimeEntityType(StrEnum):
    """Wire entity-type value for the HA ``time`` platform.

    Destined for ``servents.data_model.entity_types.EntityType`` once the
    data-model package ships it.  Lives here until that release.
    """

    TIME = "time"


class DatetimeEntityType(StrEnum):
    """Wire entity-type value for the HA ``date_time`` platform.

    Destined for ``servents.data_model.entity_types.EntityType`` once the
    data-model package ships it.  Lives here until that release.

    Note: the HA platform name is ``date_time`` (not ``datetime``) because
    ``datetime`` is a Python builtin name.  The component must register using
    ``Platform.DATE_TIME`` / ``"date_time"`` as the domain.
    """

    DATETIME = "date_time"


@serde
@dataclass(kw_only=True)
class DateConfig(EntityConfig):
    """Configuration for a ``date`` platform entity.

    Passed to the ``servents.create_entity`` service as part of the standard
    entity-config dict.  The component must have a ``date`` platform registered
    for this to create a live HA entity.

    The ``default_state`` is an ISO-8601 date string (``"YYYY-MM-DD"``) that
    the component uses when the entity has no restored state.  Pass
    ``datetime.date`` at the Domovoy call site — ``create_date`` serialises it.
    """

    entity_type: DateEntityType = DateEntityType.DATE  # pyright: ignore[reportIncompatibleVariableOverride]


@serde
@dataclass(kw_only=True)
class TimeConfig(EntityConfig):
    """Configuration for a ``time`` platform entity.

    The ``default_state`` is an ``"HH:MM:SS"`` string.  Pass
    ``datetime.time`` at the Domovoy call site — ``create_time`` serialises it.
    """

    entity_type: TimeEntityType = TimeEntityType.TIME  # pyright: ignore[reportIncompatibleVariableOverride]


@serde
@dataclass(kw_only=True)
class DatetimeConfig(EntityConfig):
    """Configuration for a ``date_time`` platform entity.

    The ``default_state`` is an ISO-8601 datetime string with timezone offset
    (``"YYYY-MM-DDTHH:MM:SS+HH:MM"``).  Pass a ``datetime.datetime`` at the
    Domovoy call site — ``create_datetime`` serialises and localises it.
    """

    entity_type: DatetimeEntityType = DatetimeEntityType.DATETIME  # pyright: ignore[reportIncompatibleVariableOverride]


__all__ = [
    "DateConfig",
    "DateEntityType",
    "DatetimeConfig",
    "DatetimeEntityType",
    "TimeConfig",
    "TimeEntityType",
]
