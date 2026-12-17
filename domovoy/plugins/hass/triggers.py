"""Typed trigger builder dataclasses for Home Assistant's trigger platforms.

Each builder serialises to the ``dict`` that ``listen_trigger`` already accepts
via its ``to_hass_dict()`` method. ``listen_trigger`` is overloaded so callers
can pass a builder directly instead of hand-writing the platform dict.

Usage::

    from domovoy.plugins.hass.triggers import StateTrigger, NumericStateTrigger

    await self.hass.listen_trigger(
        StateTrigger(entity_id=motion, to="on", for_=Interval(seconds=30)),
        self.on_motion,
    )

The ``for_`` and ``offset`` parameters accept ``Interval | timedelta | str``;
they are coerced via ``to_interval()`` at construction time and serialised as
``{"seconds": N}`` inside ``to_hass_dict()``.

Validation is performed at construction (e.g. ``NumericStateTrigger`` requires
at least one of ``above`` or ``below``).
"""

from __future__ import annotations

import datetime
from dataclasses import KW_ONLY, dataclass, field
from typing import Any, Protocol, runtime_checkable

from domovoy.applications.types import Interval, to_interval

from .types import EntityID, HassData

# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class TriggerBuilder(Protocol):
    """Protocol implemented by every typed trigger builder.

    Any object with a ``to_hass_dict()`` method that returns a ``HassData``
    mapping satisfies this protocol.
    """

    def to_hass_dict(self) -> HassData:
        """Return the HA trigger configuration dict for this trigger."""
        ...


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------


def _interval_to_ha(interval: Interval) -> dict[str, Any]:
    """Serialise an ``Interval`` to the HA duration dict ``{"seconds": N}``."""
    total_seconds = interval.to_timedelta().total_seconds()
    return {"seconds": int(total_seconds)}


def _coerce_interval(value: Interval | datetime.timedelta | str) -> Interval:
    return to_interval(value)


def _entity_id_list(entity_id: EntityID | list[EntityID] | str | list[str]) -> str | list[str]:
    """Coerce entity_id(s) to str or list[str] for the HA wire format."""
    if isinstance(entity_id, list):
        return [str(e) for e in entity_id]
    return str(entity_id)


# ---------------------------------------------------------------------------
# State trigger
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StateTrigger:
    """Trigger when an entity's state changes.

    Mirrors the HA ``state`` trigger platform.

    Args:
        entity_id: Entity or list of entities to watch.
        to: Optional target state value(s) to match.
        from_: Optional source state value(s) to match.
        for_: Optional stable-state duration; the trigger fires only if the
            entity remains in the target state for this long.
        attribute: Optional attribute to watch instead of the main state.
        not_to: Optional state value(s) that the new state must NOT match.
        not_from: Optional state value(s) that the old state must NOT match.

    Example::

        StateTrigger(entity_id="binary_sensor.motion", to="on")
        StateTrigger(entity_id=motion_sensor, to="on", for_=Interval(seconds=30))

    """

    entity_id: EntityID | list[EntityID] | str | list[str]
    _: KW_ONLY
    to: str | list[str] | None = None
    from_: str | list[str] | None = None
    for_: Interval | datetime.timedelta | str | None = None
    attribute: str | None = None
    not_to: str | list[str] | None = None
    not_from: str | list[str] | None = None

    def to_hass_dict(self) -> HassData:
        """Serialise to the HA ``state`` trigger dict."""
        d: dict[str, Any] = {
            "platform": "state",
            "entity_id": _entity_id_list(self.entity_id),
        }
        if self.to is not None:
            d["to"] = self.to
        if self.from_ is not None:
            d["from"] = self.from_
        if self.for_ is not None:
            d["for"] = _interval_to_ha(_coerce_interval(self.for_))
        if self.attribute is not None:
            d["attribute"] = self.attribute
        if self.not_to is not None:
            d["not_to"] = self.not_to
        if self.not_from is not None:
            d["not_from"] = self.not_from
        return d  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# NumericState trigger
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NumericStateTrigger:
    """Trigger when a numeric entity's state crosses a threshold.

    Mirrors the HA ``numeric_state`` trigger platform.

    At least one of ``above`` or ``below`` must be provided.

    Args:
        entity_id: Entity or list of entities to watch.
        above: Optional lower bound; triggers when value rises above this.
        below: Optional upper bound; triggers when value falls below this.
        for_: Optional stable-state duration.
        attribute: Optional attribute to evaluate instead of main state.
        value_template: Optional Jinja2 template rendering to the numeric value.

    Raises:
        ValueError: If neither ``above`` nor ``below`` is specified.

    Example::

        NumericStateTrigger(entity_id=temp_sensor, above=28.0)
        NumericStateTrigger(entity_id=temp_sensor, above=18.0, below=25.0)

    """

    entity_id: EntityID | list[EntityID] | str | list[str]
    _: KW_ONLY
    above: float | int | None = None
    below: float | int | None = None
    for_: Interval | datetime.timedelta | str | None = None
    attribute: str | None = None
    value_template: str | None = None

    def __post_init__(self) -> None:
        if self.above is None and self.below is None:
            msg = "NumericStateTrigger requires at least one of 'above' or 'below'"
            raise ValueError(msg)

    def to_hass_dict(self) -> HassData:
        """Serialise to the HA ``numeric_state`` trigger dict."""
        d: dict[str, Any] = {
            "platform": "numeric_state",
            "entity_id": _entity_id_list(self.entity_id),
        }
        if self.above is not None:
            d["above"] = self.above
        if self.below is not None:
            d["below"] = self.below
        if self.for_ is not None:
            d["for"] = _interval_to_ha(_coerce_interval(self.for_))
        if self.attribute is not None:
            d["attribute"] = self.attribute
        if self.value_template is not None:
            d["value_template"] = self.value_template
        return d  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Time trigger
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TimeTrigger:
    """Trigger at a specific time, or when an input_datetime entity fires.

    Mirrors the HA ``time`` trigger platform.

    Args:
        at: Time string in ``HH:MM``, ``HH:MM:SS`` format, or an entity_id
            string/``EntityID`` for ``input_datetime`` / ``sensor`` entities.
            Can also be a list of mixed values.

    Example::

        TimeTrigger(at="07:00")
        TimeTrigger(at=["07:00", "12:00", "18:00"])
        TimeTrigger(at=input_datetime_entity)

    """

    at: str | EntityID | list[str | EntityID]

    def to_hass_dict(self) -> HassData:
        """Serialise to the HA ``time`` trigger dict."""
        if isinstance(self.at, list):
            at_value: str | list[str] = [str(a) for a in self.at]
        else:
            at_value = str(self.at)
        return {"platform": "time", "at": at_value}  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# TimePattern trigger
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TimePatternTrigger:
    """Trigger on a time pattern (cron-like for hours, minutes, seconds).

    Mirrors the HA ``time_pattern`` trigger platform.

    At least one of ``hours``, ``minutes``, or ``seconds`` must be provided.

    Args:
        hours: Hour(s) to match; ``"*"`` for every hour, ``"/2"`` for every
            2 hours, or a specific value (``"0"``--``"23"``).
        minutes: Minute(s) to match; same format as ``hours``.
        seconds: Second(s) to match; same format as ``hours``.

    Raises:
        ValueError: If none of the fields are specified.

    Example::

        TimePatternTrigger(minutes="/5")    # every 5 minutes
        TimePatternTrigger(hours="*", minutes="0", seconds="0")  # every hour

    """

    hours: str | int | None = None
    minutes: str | int | None = None
    seconds: str | int | None = None

    def __post_init__(self) -> None:
        if self.hours is None and self.minutes is None and self.seconds is None:
            msg = "TimePatternTrigger requires at least one of 'hours', 'minutes', or 'seconds'"
            raise ValueError(msg)

    def to_hass_dict(self) -> HassData:
        """Serialise to the HA ``time_pattern`` trigger dict."""
        d: dict[str, Any] = {"platform": "time_pattern"}
        if self.hours is not None:
            d["hours"] = str(self.hours)
        if self.minutes is not None:
            d["minutes"] = str(self.minutes)
        if self.seconds is not None:
            d["seconds"] = str(self.seconds)
        return d  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Sun trigger
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SunTrigger:
    """Trigger at sunrise or sunset (with an optional offset).

    Mirrors the HA ``sun`` trigger platform.

    Args:
        event: ``"sunrise"`` or ``"sunset"``.
        offset: Optional positive or negative duration relative to the event.

    Raises:
        ValueError: If ``event`` is not ``"sunrise"`` or ``"sunset"``.

    Example::

        SunTrigger(event="sunrise")
        SunTrigger(event="sunset", offset=Interval(minutes=-30))

    """

    event: str
    offset: Interval | datetime.timedelta | str | None = None

    def __post_init__(self) -> None:
        if self.event not in ("sunrise", "sunset"):
            msg = f"SunTrigger.event must be 'sunrise' or 'sunset', got '{self.event}'"
            raise ValueError(msg)

    def to_hass_dict(self) -> HassData:
        """Serialise to the HA ``sun`` trigger dict."""
        d: dict[str, Any] = {"platform": "sun", "event": self.event}
        if self.offset is not None:
            interval = _coerce_interval(self.offset)
            total_seconds = int(interval.to_timedelta().total_seconds())
            # HA accepts offset as a signed integer seconds string (e.g. "-1800")
            d["offset"] = str(total_seconds)
        return d  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Zone trigger
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ZoneTrigger:
    """Trigger when a person/device tracker enters or leaves a zone.

    Mirrors the HA ``zone`` trigger platform.

    Args:
        entity_id: Person or device tracker entity (or list).
        zone: Zone entity_id (e.g. ``"zone.home"``).
        event: ``"enter"`` or ``"leave"``.

    Raises:
        ValueError: If ``event`` is not ``"enter"`` or ``"leave"``.

    Example::

        ZoneTrigger(entity_id=person.carlos, zone="zone.home", event="enter")

    """

    entity_id: EntityID | list[EntityID] | str | list[str]
    zone: EntityID | str
    event: str = "enter"

    def __post_init__(self) -> None:
        if self.event not in ("enter", "leave"):
            msg = f"ZoneTrigger.event must be 'enter' or 'leave', got '{self.event}'"
            raise ValueError(msg)

    def to_hass_dict(self) -> HassData:
        """Serialise to the HA ``zone`` trigger dict."""
        d: dict[str, Any] = {
            "platform": "zone",
            "entity_id": _entity_id_list(self.entity_id),
            "zone": str(self.zone),
            "event": self.event,
        }
        return d  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Template trigger
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TemplateTrigger:
    """Trigger when a Jinja2 template evaluates to ``True``.

    Mirrors the HA ``template`` trigger platform.

    Args:
        value_template: Jinja2 template that should evaluate to ``true``/``false``.
        for_: Optional stable-state duration; the trigger fires only if the
            template remains truthy for this long.

    Example::

        TemplateTrigger("{{ states('sensor.power') | float > 1000 }}")

    """

    value_template: str
    for_: Interval | datetime.timedelta | str | None = None

    def to_hass_dict(self) -> HassData:
        """Serialise to the HA ``template`` trigger dict."""
        d: dict[str, Any] = {"platform": "template", "value_template": self.value_template}
        if self.for_ is not None:
            d["for"] = _interval_to_ha(_coerce_interval(self.for_))
        return d  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# MQTT trigger
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MqttTrigger:
    """Trigger on an MQTT message.

    Mirrors the HA ``mqtt`` trigger platform.

    Args:
        topic: MQTT topic to subscribe to. Wildcards ``+`` and ``#`` are
            supported (HA passes them through to the broker).
        payload: Optional payload value to match; if ``None``, any message fires.
        encoding: Optional encoding (default ``"utf-8"``).
        qos: Optional QoS level (0, 1, or 2).

    Example::

        MqttTrigger(topic="zigbee2mqtt/button/action", payload="single")

    """

    topic: str
    payload: str | None = None
    encoding: str | None = None
    qos: int | None = None

    def to_hass_dict(self) -> HassData:
        """Serialise to the HA ``mqtt`` trigger dict."""
        d: dict[str, Any] = {"platform": "mqtt", "topic": self.topic}
        if self.payload is not None:
            d["payload"] = self.payload
        if self.encoding is not None:
            d["encoding"] = self.encoding
        if self.qos is not None:
            d["qos"] = self.qos
        return d  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Event trigger
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EventTrigger:
    """Trigger on a Home Assistant event.

    Mirrors the HA ``event`` trigger platform.

    Args:
        event_type: HA event type string (or list of strings) to match.
        event_data: Optional dict of key/value pairs that must be present in
            the event data for the trigger to fire.
        context: Optional dict of context fields to match (e.g. ``user_id``).

    Example::

        EventTrigger(event_type="zha_event", event_data={"device_ieee": "aa:bb:cc:dd"})

    """

    event_type: str | list[str]
    event_data: HassData | None = None
    context: HassData | None = None

    def to_hass_dict(self) -> HassData:
        """Serialise to the HA ``event`` trigger dict."""
        d: dict[str, Any] = {"platform": "event", "event_type": self.event_type}
        if self.event_data is not None:
            d["event_data"] = self.event_data
        if self.context is not None:
            d["context"] = self.context
        return d  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Device trigger
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DeviceTrigger:
    """Trigger on a device automation action.

    Mirrors the HA ``device`` trigger platform. The exact fields depend on the
    device and integration; use ``hass.send_raw_command`` or the UI trigger
    picker to discover the required ``type`` / ``subtype`` for your device.

    Args:
        device_id: The HA device ID (not entity_id).
        domain: Integration domain (e.g. ``"zha"``, ``"deconz"``).
        type: Trigger type (device-specific; e.g. ``"action"``).
        subtype: Trigger sub-type (device-specific; e.g. ``"turn_on"``).
        extra: Additional platform-specific key/value pairs merged into the dict.

    Example::

        DeviceTrigger(
            device_id="abc123",
            domain="zha",
            type="action",
            subtype="single",
        )

    """

    device_id: str
    domain: str
    type: str
    subtype: str | None = None
    extra: dict[str, str | int | float | bool | None] = field(default_factory=dict)

    def to_hass_dict(self) -> HassData:
        """Serialise to the HA ``device`` trigger dict."""
        d: dict[str, Any] = {
            "platform": "device",
            "device_id": self.device_id,
            "domain": self.domain,
            "type": self.type,
        }
        if self.subtype is not None:
            d["subtype"] = self.subtype
        d.update(self.extra)
        return d  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Device trigger discovery result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DeviceTriggerInfo:
    """Discovered device trigger info from ``device_automation/trigger/list``.

    Encapsulates a discovered device automation trigger, ready to be converted to a
    :class:`DeviceTrigger` via :meth:`to_trigger` for use with
    :meth:`~domovoy.plugins.hass.HassPlugin.listen_trigger`.

    Attributes:
        type: Integration-specific trigger type (e.g. ``"action"``).
        subtype: Integration-specific trigger subtype (e.g. ``"single"``).
        domain: Integration domain (e.g. ``"zha"``, ``"deconz"``).
        device_id: The HA device ID that supports this trigger.
        extra: Any additional platform-specific fields from the discovery response.

    """

    type: str
    subtype: str
    domain: str
    device_id: str
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, device_id: str, data: HassData) -> DeviceTriggerInfo:
        """Parse a device trigger from HA's ``device_automation/trigger/list`` response.

        Args:
            device_id: The device ID (used in all discovered triggers).
            data: The trigger dict from HA's list response.

        Returns:
            A new DeviceTriggerInfo instance.

        """
        return cls(
            type=str(data.get("type", "")),
            subtype=str(data.get("subtype", "")),
            domain=str(data.get("domain", "")),
            device_id=device_id,
            extra={k: v for k, v in data.items() if k not in ("type", "subtype", "domain")},
        )

    def to_trigger(self) -> DeviceTrigger:
        """Convert to a :class:`DeviceTrigger` for use with ``listen_trigger``.

        The returned builder can be passed directly to
        :meth:`~domovoy.plugins.hass.HassPlugin.listen_trigger`.

        Returns:
            A DeviceTrigger configured for this discovered trigger.

        """
        return DeviceTrigger(
            device_id=self.device_id,
            domain=self.domain,
            type=self.type,
            subtype=self.subtype or None,
            extra=self.extra,
        )


# ---------------------------------------------------------------------------
# Public re-exports
# ---------------------------------------------------------------------------

__all__ = [
    "DeviceTrigger",
    "DeviceTriggerInfo",
    "EventTrigger",
    "MqttTrigger",
    "NumericStateTrigger",
    "StateTrigger",
    "SunTrigger",
    "TemplateTrigger",
    "TimePatternTrigger",
    "TimeTrigger",
    "TriggerBuilder",
    "ZoneTrigger",
]
