"""Typed wrappers for well-known Home Assistant events.

A small catalog of frozen dataclasses with ``from_event_data()`` parsers for
the highest-traffic HA bus events. Use them with
``self.callbacks.listen_typed_event(...)`` to receive a typed payload instead
of a raw ``dict[str, Any]``:

    from domovoy.plugins.hass.events import AutomationTriggered

    class MyApp(AppBase[MyConfig]):
        async def initialize(self) -> None:
            self.callbacks.listen_typed_event(AutomationTriggered, self.on_automation)

        async def on_automation(self, ev: AutomationTriggered) -> None:
            self.log.info("{name} fired from {source}", name=ev.name, source=ev.source)

Each event class carries the HA bus event name it corresponds to in its
``event_name`` class attribute, so the listener sugar does not need a
separate event-name argument. Unknown keys in the raw payload are ignored
(pyserde drops keys that are not declared fields), which keeps parsing
robust across HA versions that add fields.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar, Self, TypeVar

from serde import deserialize, from_dict


class HassEvent:
    """Base class for typed well-known Home Assistant event payloads.

    Subclasses are frozen pyserde dataclasses that declare the HA bus event
    name they parse via the ``event_name`` class attribute.
    """

    event_name: ClassVar[str]

    @classmethod
    def from_event_data(cls, data: dict[str, Any]) -> Self:
        """Parse a raw HA event data dict into this typed event.

        Raises on malformed payloads — use :func:`parse_event_or_none` for the
        log-and-drop behavior used by ``listen_typed_event``.
        """
        return from_dict(cls, data)


TEvent = TypeVar("TEvent", bound=HassEvent)


def parse_event_or_none(event_type: type[TEvent], data: dict[str, Any]) -> TEvent | None:
    """Parse raw event data into ``event_type``, returning None on failure.

    Never raises: any deserialization error (missing required field, wrong
    type, non-dict payload) results in None so callers can log a warning and
    drop the event instead of crashing the app.
    """
    try:
        return event_type.from_event_data(data)
    except Exception:  # malformed payloads must never crash the app
        return None


@deserialize
@dataclass(frozen=True)
class AutomationTriggered(HassEvent):
    """``automation_triggered`` — an automation rule ran.

    Example payload::

        {"entity_id": "automation.wake_up", "name": "Wake Up", "source": "state of binary_sensor.bed"}
    """

    event_name: ClassVar[str] = "automation_triggered"

    entity_id: str
    name: str
    source: str | None = None


@deserialize
@dataclass(frozen=True)
class ScriptStarted(HassEvent):
    """``script_started`` — a script began executing.

    Example payload::

        {"entity_id": "script.goodnight", "name": "Goodnight"}
    """

    event_name: ClassVar[str] = "script_started"

    entity_id: str
    name: str


@deserialize
@dataclass(frozen=True)
class TimerFinished(HassEvent):
    """``timer.finished`` — a ``timer.*`` helper entity ran to completion.

    Example payload::

        {"entity_id": "timer.laundry", "finished_at": "2026-07-02T10:00:00+00:00"}
    """

    event_name: ClassVar[str] = "timer.finished"

    entity_id: str
    finished_at: str | None = None


@deserialize
@dataclass(frozen=True)
class CallService(HassEvent):
    """``call_service`` — any service call on the HA bus.

    Example payload::

        {"domain": "light", "service": "turn_on",
         "service_data": {"entity_id": ["light.kitchen"], "brightness": 255}}
    """

    event_name: ClassVar[str] = "call_service"

    domain: str
    service: str
    service_data: dict[str, Any] = field(default_factory=dict)


@deserialize
@dataclass(frozen=True)
class ZhaEvent(HassEvent):
    """``zha_event`` — a ZHA device emitted an event (e.g. remote button press).

    Example payload::

        {"device_ieee": "00:11:22:33:44:55:66:77", "unique_id": "00:11:22:33:44:55:66:77:1:0x0006",
         "device_id": "abc123", "endpoint_id": 1, "cluster_id": 6,
         "command": "single", "args": [], "params": {}}
    """

    event_name: ClassVar[str] = "zha_event"

    command: str
    device_id: str | None = None
    device_ieee: str | None = None
    unique_id: str | None = None
    endpoint_id: int | None = None
    cluster_id: int | None = None
    args: list[Any] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)


@deserialize
@dataclass(frozen=True)
class MobileAppNotificationAction(HassEvent):
    """``mobile_app_notification_action`` — a notification action button was tapped.

    Field availability differs between the iOS and Android companion apps, so
    everything except ``action`` is optional.

    Example payload::

        {"action": "OPEN_DOOR", "tag": "door-notification", "device_id": "phone-abc123"}
    """

    event_name: ClassVar[str] = "mobile_app_notification_action"

    action: str
    tag: str | None = None
    device_id: str | None = None
