"""Tests for Typed trigger builders for ``listen_trigger``.

Coverage:
- Golden dict tests for every trigger builder against the HA trigger schema.
- Interval / timedelta / str coercion for ``for_`` and ``offset`` fields.
- Validation errors (NumericStateTrigger missing bounds, SunTrigger bad event, etc.).
- ``TriggerBuilder`` protocol check.
- ``listen_trigger`` accepts both raw dicts and builder instances.
"""

from __future__ import annotations

import datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppWrapper
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.triggers import (
    DeviceTrigger,
    EventTrigger,
    MqttTrigger,
    NumericStateTrigger,
    StateTrigger,
    SunTrigger,
    TemplateTrigger,
    TimeTrigger,
    TimePatternTrigger,
    TriggerBuilder,
    ZoneTrigger,
)
from domovoy.plugins.hass.types import EntityID, HassData


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _motion() -> EntityID:
    return EntityID("binary_sensor.motion")


def _temp() -> EntityID:
    return EntityID("sensor.temperature")


def _person() -> EntityID:
    return EntityID("person.carlos")


# ---------------------------------------------------------------------------
# StateTrigger
# ---------------------------------------------------------------------------


class TestStateTrigger:
    def test_minimal(self) -> None:
        t = StateTrigger(entity_id="binary_sensor.motion")
        assert t.to_hass_dict() == {
            "platform": "state",
            "entity_id": "binary_sensor.motion",
        }

    def test_with_to(self) -> None:
        t = StateTrigger(entity_id="binary_sensor.motion", to="on")
        d = t.to_hass_dict()
        assert d["to"] == "on"
        assert d["platform"] == "state"

    def test_with_from(self) -> None:
        t = StateTrigger(entity_id="binary_sensor.motion", from_="off")
        d = t.to_hass_dict()
        assert d["from"] == "off"

    def test_with_for_interval(self) -> None:
        t = StateTrigger(entity_id="binary_sensor.motion", to="on", for_=Interval(seconds=30))
        d = t.to_hass_dict()
        assert d["for"] == {"seconds": 30}

    def test_with_for_timedelta(self) -> None:
        t = StateTrigger(
            entity_id="binary_sensor.motion",
            to="on",
            for_=datetime.timedelta(minutes=5),
        )
        d = t.to_hass_dict()
        assert d["for"] == {"seconds": 300}

    def test_with_for_string(self) -> None:
        t = StateTrigger(entity_id="binary_sensor.motion", to="on", for_="2m")
        d = t.to_hass_dict()
        assert d["for"] == {"seconds": 120}

    def test_with_attribute(self) -> None:
        t = StateTrigger(entity_id="light.living_room", attribute="brightness")
        d = t.to_hass_dict()
        assert d["attribute"] == "brightness"

    def test_with_not_to_not_from(self) -> None:
        t = StateTrigger(
            entity_id="binary_sensor.motion",
            not_to="unavailable",
            not_from="unknown",
        )
        d = t.to_hass_dict()
        assert d["not_to"] == "unavailable"
        assert d["not_from"] == "unknown"

    def test_entity_id_list(self) -> None:
        t = StateTrigger(entity_id=["binary_sensor.a", "binary_sensor.b"], to="on")
        d = t.to_hass_dict()
        assert d["entity_id"] == ["binary_sensor.a", "binary_sensor.b"]

    def test_entity_id_typed(self) -> None:
        motion = _motion()
        t = StateTrigger(entity_id=motion, to="on")
        d = t.to_hass_dict()
        assert d["entity_id"] == "binary_sensor.motion"

    def test_entity_id_typed_list(self) -> None:
        ids = [EntityID("binary_sensor.a"), EntityID("binary_sensor.b")]
        t = StateTrigger(entity_id=ids, to="on")
        d = t.to_hass_dict()
        assert d["entity_id"] == ["binary_sensor.a", "binary_sensor.b"]

    def test_omits_none_fields(self) -> None:
        t = StateTrigger(entity_id="binary_sensor.motion")
        d = t.to_hass_dict()
        assert "to" not in d
        assert "from" not in d
        assert "for" not in d
        assert "attribute" not in d
        assert "not_to" not in d
        assert "not_from" not in d

    def test_frozen(self) -> None:
        t = StateTrigger(entity_id="binary_sensor.motion", to="on")
        with pytest.raises((AttributeError, TypeError)):
            t.to = "off"  # type: ignore[misc]

    def test_to_list(self) -> None:
        t = StateTrigger(entity_id="binary_sensor.motion", to=["on", "off"])
        d = t.to_hass_dict()
        assert d["to"] == ["on", "off"]

    def test_golden_full(self) -> None:
        """Full golden test against documented HA schema."""
        t = StateTrigger(
            entity_id="binary_sensor.motion",
            to="on",
            from_="off",
            for_=Interval(seconds=30),
            attribute=None,
        )
        assert t.to_hass_dict() == {
            "platform": "state",
            "entity_id": "binary_sensor.motion",
            "to": "on",
            "from": "off",
            "for": {"seconds": 30},
        }


# ---------------------------------------------------------------------------
# NumericStateTrigger
# ---------------------------------------------------------------------------


class TestNumericStateTrigger:
    def test_above_only(self) -> None:
        t = NumericStateTrigger(entity_id=_temp(), above=28.0)
        d = t.to_hass_dict()
        assert d == {
            "platform": "numeric_state",
            "entity_id": "sensor.temperature",
            "above": 28.0,
        }

    def test_below_only(self) -> None:
        t = NumericStateTrigger(entity_id=_temp(), below=18.0)
        d = t.to_hass_dict()
        assert d["below"] == 18.0
        assert "above" not in d

    def test_above_and_below(self) -> None:
        t = NumericStateTrigger(entity_id=_temp(), above=18.0, below=25.0)
        d = t.to_hass_dict()
        assert d["above"] == 18.0
        assert d["below"] == 25.0

    def test_requires_above_or_below(self) -> None:
        with pytest.raises(ValueError, match=r"above.*below|below.*above"):
            NumericStateTrigger(entity_id=_temp())

    def test_for_interval(self) -> None:
        t = NumericStateTrigger(entity_id=_temp(), above=25.0, for_=Interval(minutes=2))
        d = t.to_hass_dict()
        assert d["for"] == {"seconds": 120}

    def test_for_timedelta(self) -> None:
        t = NumericStateTrigger(
            entity_id=_temp(),
            above=25.0,
            for_=datetime.timedelta(seconds=90),
        )
        d = t.to_hass_dict()
        assert d["for"] == {"seconds": 90}

    def test_for_string(self) -> None:
        t = NumericStateTrigger(entity_id=_temp(), above=25.0, for_="1m30s")
        d = t.to_hass_dict()
        assert d["for"] == {"seconds": 90}

    def test_attribute(self) -> None:
        t = NumericStateTrigger(entity_id=_temp(), above=50, attribute="battery_level")
        d = t.to_hass_dict()
        assert d["attribute"] == "battery_level"

    def test_value_template(self) -> None:
        t = NumericStateTrigger(
            entity_id=_temp(),
            above=0,
            value_template="{{ value | float }}",
        )
        d = t.to_hass_dict()
        assert d["value_template"] == "{{ value | float }}"

    def test_golden(self) -> None:
        t = NumericStateTrigger(
            entity_id="sensor.temperature",
            above=28.0,
            for_=Interval(seconds=60),
        )
        assert t.to_hass_dict() == {
            "platform": "numeric_state",
            "entity_id": "sensor.temperature",
            "above": 28.0,
            "for": {"seconds": 60},
        }

    def test_entity_id_list(self) -> None:
        t = NumericStateTrigger(entity_id=["sensor.a", "sensor.b"], above=0)
        d = t.to_hass_dict()
        assert d["entity_id"] == ["sensor.a", "sensor.b"]


# ---------------------------------------------------------------------------
# TimeTrigger
# ---------------------------------------------------------------------------


class TestTimeTrigger:
    def test_string_time(self) -> None:
        t = TimeTrigger(at="07:00")
        assert t.to_hass_dict() == {"platform": "time", "at": "07:00"}

    def test_list_of_times(self) -> None:
        t = TimeTrigger(at=["07:00", "12:00", "18:00"])
        d = t.to_hass_dict()
        assert d["at"] == ["07:00", "12:00", "18:00"]

    def test_entity_id(self) -> None:
        dt_entity = EntityID("input_datetime.morning_alarm")
        t = TimeTrigger(at=dt_entity)
        d = t.to_hass_dict()
        assert d["at"] == "input_datetime.morning_alarm"

    def test_list_mixed_entity_and_string(self) -> None:
        dt_entity = EntityID("input_datetime.morning_alarm")
        t = TimeTrigger(at=[dt_entity, "12:00"])
        d = t.to_hass_dict()
        assert d["at"] == ["input_datetime.morning_alarm", "12:00"]

    def test_golden(self) -> None:
        t = TimeTrigger(at="08:30:00")
        assert t.to_hass_dict() == {"platform": "time", "at": "08:30:00"}


# ---------------------------------------------------------------------------
# TimePatternTrigger
# ---------------------------------------------------------------------------


class TestTimePatternTrigger:
    def test_minutes_only(self) -> None:
        t = TimePatternTrigger(minutes="/5")
        assert t.to_hass_dict() == {"platform": "time_pattern", "minutes": "/5"}

    def test_hours_and_minutes(self) -> None:
        t = TimePatternTrigger(hours="*", minutes="0")
        d = t.to_hass_dict()
        assert d["hours"] == "*"
        assert d["minutes"] == "0"
        assert "seconds" not in d

    def test_all_fields(self) -> None:
        t = TimePatternTrigger(hours="0", minutes="0", seconds="0")
        d = t.to_hass_dict()
        assert d == {"platform": "time_pattern", "hours": "0", "minutes": "0", "seconds": "0"}

    def test_requires_at_least_one_field(self) -> None:
        with pytest.raises(ValueError, match=r"hours.*minutes.*seconds|one of"):
            TimePatternTrigger()

    def test_int_coerced_to_str(self) -> None:
        t = TimePatternTrigger(seconds=30)
        d = t.to_hass_dict()
        assert d["seconds"] == "30"

    def test_golden_every_5_minutes(self) -> None:
        t = TimePatternTrigger(minutes="/5")
        assert t.to_hass_dict() == {"platform": "time_pattern", "minutes": "/5"}


# ---------------------------------------------------------------------------
# SunTrigger
# ---------------------------------------------------------------------------


class TestSunTrigger:
    def test_sunrise_no_offset(self) -> None:
        t = SunTrigger(event="sunrise")
        assert t.to_hass_dict() == {"platform": "sun", "event": "sunrise"}

    def test_sunset_no_offset(self) -> None:
        t = SunTrigger(event="sunset")
        assert t.to_hass_dict() == {"platform": "sun", "event": "sunset"}

    def test_sunset_with_interval_offset(self) -> None:
        t = SunTrigger(event="sunset", offset=Interval(minutes=-30))
        d = t.to_hass_dict()
        assert d["event"] == "sunset"
        assert d["offset"] == "-1800"

    def test_sunrise_with_positive_offset(self) -> None:
        t = SunTrigger(event="sunrise", offset=Interval(minutes=15))
        d = t.to_hass_dict()
        assert d["offset"] == "900"

    def test_offset_timedelta(self) -> None:
        t = SunTrigger(event="sunrise", offset=datetime.timedelta(minutes=-20))
        d = t.to_hass_dict()
        assert d["offset"] == "-1200"

    def test_offset_string(self) -> None:
        # Positive offset string (Interval.parse does not support negative strings;
        # use Interval(minutes=-N) for negative offsets).
        t = SunTrigger(event="sunrise", offset="30m")
        d = t.to_hass_dict()
        assert d["offset"] == "1800"

    def test_invalid_event(self) -> None:
        with pytest.raises(ValueError, match=r"sunrise.*sunset|sunset.*sunrise"):
            SunTrigger(event="moonrise")

    def test_golden(self) -> None:
        t = SunTrigger(event="sunset", offset=Interval(minutes=-30))
        assert t.to_hass_dict() == {
            "platform": "sun",
            "event": "sunset",
            "offset": "-1800",
        }


# ---------------------------------------------------------------------------
# ZoneTrigger
# ---------------------------------------------------------------------------


class TestZoneTrigger:
    def test_enter(self) -> None:
        t = ZoneTrigger(entity_id=_person(), zone="zone.home", event="enter")
        assert t.to_hass_dict() == {
            "platform": "zone",
            "entity_id": "person.carlos",
            "zone": "zone.home",
            "event": "enter",
        }

    def test_leave(self) -> None:
        t = ZoneTrigger(entity_id=_person(), zone="zone.home", event="leave")
        assert t.to_hass_dict()["event"] == "leave"

    def test_default_event_is_enter(self) -> None:
        t = ZoneTrigger(entity_id=_person(), zone="zone.home")
        assert t.to_hass_dict()["event"] == "enter"

    def test_invalid_event(self) -> None:
        with pytest.raises(ValueError, match=r"enter.*leave|leave.*enter"):
            ZoneTrigger(entity_id=_person(), zone="zone.home", event="pass")

    def test_entity_id_list(self) -> None:
        t = ZoneTrigger(
            entity_id=["person.carlos", "device_tracker.phone"],  # str list
            zone="zone.home",
        )
        d = t.to_hass_dict()
        assert d["entity_id"] == ["person.carlos", "device_tracker.phone"]

    def test_zone_as_entity_id_object(self) -> None:
        zone = EntityID("zone.school")
        t = ZoneTrigger(entity_id=_person(), zone=zone)
        d = t.to_hass_dict()
        assert d["zone"] == "zone.school"

    def test_golden(self) -> None:
        t = ZoneTrigger(entity_id="person.carlos", zone="zone.home", event="enter")
        assert t.to_hass_dict() == {
            "platform": "zone",
            "entity_id": "person.carlos",
            "zone": "zone.home",
            "event": "enter",
        }


# ---------------------------------------------------------------------------
# TemplateTrigger
# ---------------------------------------------------------------------------


class TestTemplateTrigger:
    def test_minimal(self) -> None:
        t = TemplateTrigger("{{ states('sensor.power') | float > 1000 }}")
        assert t.to_hass_dict() == {
            "platform": "template",
            "value_template": "{{ states('sensor.power') | float > 1000 }}",
        }

    def test_with_for(self) -> None:
        t = TemplateTrigger(
            "{{ states('sensor.power') | float > 1000 }}",
            for_=Interval(seconds=10),
        )
        d = t.to_hass_dict()
        assert d["for"] == {"seconds": 10}

    def test_for_timedelta(self) -> None:
        t = TemplateTrigger("{{ true }}", for_=datetime.timedelta(minutes=1))
        d = t.to_hass_dict()
        assert d["for"] == {"seconds": 60}

    def test_golden(self) -> None:
        t = TemplateTrigger(
            "{{ states('sensor.power') | float > 1000 }}",
            for_=Interval(seconds=10),
        )
        assert t.to_hass_dict() == {
            "platform": "template",
            "value_template": "{{ states('sensor.power') | float > 1000 }}",
            "for": {"seconds": 10},
        }


# ---------------------------------------------------------------------------
# MqttTrigger
# ---------------------------------------------------------------------------


class TestMqttTrigger:
    def test_minimal(self) -> None:
        t = MqttTrigger(topic="zigbee2mqtt/button/action")
        assert t.to_hass_dict() == {
            "platform": "mqtt",
            "topic": "zigbee2mqtt/button/action",
        }

    def test_with_payload(self) -> None:
        t = MqttTrigger(topic="zigbee2mqtt/button/action", payload="single")
        d = t.to_hass_dict()
        assert d["payload"] == "single"

    def test_with_encoding(self) -> None:
        t = MqttTrigger(topic="test/topic", encoding="utf-8")
        d = t.to_hass_dict()
        assert d["encoding"] == "utf-8"

    def test_with_qos(self) -> None:
        t = MqttTrigger(topic="test/topic", qos=1)
        d = t.to_hass_dict()
        assert d["qos"] == 1

    def test_omits_none_fields(self) -> None:
        t = MqttTrigger(topic="test/topic")
        d = t.to_hass_dict()
        assert "payload" not in d
        assert "encoding" not in d
        assert "qos" not in d

    def test_golden(self) -> None:
        t = MqttTrigger(topic="zigbee2mqtt/button/action", payload="single", qos=0)
        assert t.to_hass_dict() == {
            "platform": "mqtt",
            "topic": "zigbee2mqtt/button/action",
            "payload": "single",
            "qos": 0,
        }


# ---------------------------------------------------------------------------
# EventTrigger
# ---------------------------------------------------------------------------


class TestEventTrigger:
    def test_minimal(self) -> None:
        t = EventTrigger(event_type="my_custom_event")
        assert t.to_hass_dict() == {
            "platform": "event",
            "event_type": "my_custom_event",
        }

    def test_list_of_event_types(self) -> None:
        t = EventTrigger(event_type=["event_a", "event_b"])
        d = t.to_hass_dict()
        assert d["event_type"] == ["event_a", "event_b"]

    def test_with_event_data(self) -> None:
        t = EventTrigger(
            event_type="zha_event",
            event_data={"device_ieee": "aa:bb:cc:dd"},
        )
        d = t.to_hass_dict()
        assert d["event_data"] == {"device_ieee": "aa:bb:cc:dd"}

    def test_with_context(self) -> None:
        t = EventTrigger(
            event_type="my_event",
            context={"user_id": "abc123"},
        )
        d = t.to_hass_dict()
        assert d["context"] == {"user_id": "abc123"}

    def test_omits_none_fields(self) -> None:
        t = EventTrigger(event_type="my_event")
        d = t.to_hass_dict()
        assert "event_data" not in d
        assert "context" not in d

    def test_golden(self) -> None:
        t = EventTrigger(
            event_type="zha_event",
            event_data={"device_ieee": "aa:bb:cc:dd", "command": "toggle"},
        )
        assert t.to_hass_dict() == {
            "platform": "event",
            "event_type": "zha_event",
            "event_data": {"device_ieee": "aa:bb:cc:dd", "command": "toggle"},
        }


# ---------------------------------------------------------------------------
# DeviceTrigger
# ---------------------------------------------------------------------------


class TestDeviceTrigger:
    def test_minimal(self) -> None:
        t = DeviceTrigger(device_id="abc123", domain="zha", type="action")
        assert t.to_hass_dict() == {
            "platform": "device",
            "device_id": "abc123",
            "domain": "zha",
            "type": "action",
        }

    def test_with_subtype(self) -> None:
        t = DeviceTrigger(device_id="abc123", domain="zha", type="action", subtype="single")
        d = t.to_hass_dict()
        assert d["subtype"] == "single"

    def test_extra_fields_merged(self) -> None:
        t = DeviceTrigger(
            device_id="abc123",
            domain="deconz",
            type="remote_button_short_press",
            extra={"event": 1002},
        )
        d = t.to_hass_dict()
        assert d["event"] == 1002

    def test_omits_subtype_when_none(self) -> None:
        t = DeviceTrigger(device_id="abc123", domain="zha", type="action")
        assert "subtype" not in t.to_hass_dict()

    def test_golden(self) -> None:
        t = DeviceTrigger(
            device_id="abc123",
            domain="zha",
            type="action",
            subtype="single",
        )
        assert t.to_hass_dict() == {
            "platform": "device",
            "device_id": "abc123",
            "domain": "zha",
            "type": "action",
            "subtype": "single",
        }


# ---------------------------------------------------------------------------
# TriggerBuilder protocol check
# ---------------------------------------------------------------------------


class TestTriggerBuilderProtocol:
    """All builders satisfy the TriggerBuilder protocol."""

    @pytest.mark.parametrize(
        "builder",
        [
            StateTrigger(entity_id="binary_sensor.motion"),
            NumericStateTrigger(entity_id="sensor.temperature", above=25.0),
            TimeTrigger(at="07:00"),
            TimePatternTrigger(minutes="/5"),
            SunTrigger(event="sunrise"),
            ZoneTrigger(entity_id="person.carlos", zone="zone.home"),
            TemplateTrigger("{{ true }}"),
            MqttTrigger(topic="test/topic"),
            EventTrigger(event_type="my_event"),
            DeviceTrigger(device_id="d1", domain="zha", type="action"),
        ],
    )
    def test_is_trigger_builder(self, builder: Any) -> None:
        assert isinstance(builder, TriggerBuilder)

    def test_plain_dict_is_not_trigger_builder(self) -> None:
        assert not isinstance({"platform": "state"}, TriggerBuilder)


# ---------------------------------------------------------------------------
# listen_trigger integration: accepts builder directly
# ---------------------------------------------------------------------------


class FakeTriggerHassCore:
    """Minimal HassCore stub that records subscribe_trigger calls."""

    def __init__(self) -> None:
        self.subscriptions: list[HassData] = []
        self.next_sub_id = 42

    def entity_exists_in_cache(self, _entity_id: EntityID) -> bool:
        return True

    def get_entity_id_by_attribute(self, _attr: str, _val: str) -> list[EntityID]:
        return []

    async def subscribe_trigger(
        self,
        callback: Any,
        trigger: HassData,
    ) -> int:
        self.subscriptions.append(trigger)
        return self.next_sub_id

    async def unsubscribe_trigger(self, sub_id: int) -> bool:
        return True

    def get_registry_areas(self) -> dict[str, Any]:
        return {}

    def get_registry_floors(self) -> dict[str, Any]:
        return {}

    def get_registry_labels(self) -> dict[str, Any]:
        return {}

    def get_registry_devices(self) -> dict[str, Any]:
        return {}

    def get_registry_entities(self) -> dict[str, Any]:
        return {}


def _make_wrapper() -> AppWrapper:
    """Build a minimal AppWrapper for plugin tests (mirrors conftest._build_app_wrapper)."""
    return AppWrapper(
        config=MagicMock(),
        app_name="test_app",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=MagicMock(),
        logging_config_name="test",
        app_name_for_logs="TestApp.test_app",
    )


def _make_plugin(hass_core: FakeTriggerHassCore) -> HassPlugin:
    """Build a HassPlugin wired to the fake HassCore."""
    wrapper = _make_wrapper()
    plugin = HassPlugin("hass", wrapper, hass_core)  # type: ignore[arg-type]
    return plugin


class TestListenTriggerAcceptsBuilders:
    """listen_trigger forwards builder.to_hass_dict() to subscribe_trigger."""

    @pytest.mark.asyncio
    async def test_accepts_raw_dict(self) -> None:
        hass_core = FakeTriggerHassCore()
        plugin = _make_plugin(hass_core)
        trigger_dict: HassData = {"platform": "state", "entity_id": "binary_sensor.motion"}

        async def cb(trigger_vars: HassData) -> None:
            pass

        await plugin.listen_trigger(trigger_dict, cb)
        assert hass_core.subscriptions == [trigger_dict]

    @pytest.mark.asyncio
    async def test_accepts_state_trigger_builder(self) -> None:
        hass_core = FakeTriggerHassCore()
        plugin = _make_plugin(hass_core)
        builder = StateTrigger(entity_id="binary_sensor.motion", to="on")

        async def cb(trigger_vars: HassData) -> None:
            pass

        await plugin.listen_trigger(builder, cb)
        assert len(hass_core.subscriptions) == 1
        assert hass_core.subscriptions[0] == {
            "platform": "state",
            "entity_id": "binary_sensor.motion",
            "to": "on",
        }

    @pytest.mark.asyncio
    async def test_accepts_numeric_state_trigger_builder(self) -> None:
        hass_core = FakeTriggerHassCore()
        plugin = _make_plugin(hass_core)
        builder = NumericStateTrigger(entity_id="sensor.temperature", above=28.0)

        async def cb(trigger_vars: HassData) -> None:
            pass

        await plugin.listen_trigger(builder, cb)
        assert hass_core.subscriptions[0]["platform"] == "numeric_state"
        assert hass_core.subscriptions[0]["above"] == 28.0

    @pytest.mark.asyncio
    async def test_accepts_sun_trigger_builder(self) -> None:
        hass_core = FakeTriggerHassCore()
        plugin = _make_plugin(hass_core)
        builder = SunTrigger(event="sunset", offset=Interval(minutes=-30))

        async def cb(trigger_vars: HassData) -> None:
            pass

        await plugin.listen_trigger(builder, cb)
        sub = hass_core.subscriptions[0]
        assert sub["platform"] == "sun"
        assert sub["event"] == "sunset"
        assert sub["offset"] == "-1800"

    @pytest.mark.asyncio
    async def test_accepts_zone_trigger_builder(self) -> None:
        hass_core = FakeTriggerHassCore()
        plugin = _make_plugin(hass_core)
        builder = ZoneTrigger(entity_id="person.carlos", zone="zone.home", event="leave")

        async def cb(trigger_vars: HassData) -> None:
            pass

        await plugin.listen_trigger(builder, cb)
        sub = hass_core.subscriptions[0]
        assert sub["platform"] == "zone"
        assert sub["event"] == "leave"

    @pytest.mark.asyncio
    async def test_returns_subscription_id_string(self) -> None:
        hass_core = FakeTriggerHassCore()
        plugin = _make_plugin(hass_core)
        builder = StateTrigger(entity_id="binary_sensor.motion")

        async def cb(trigger_vars: HassData) -> None:
            pass

        sub_id = await plugin.listen_trigger(builder, cb)
        assert sub_id == "42"


# ---------------------------------------------------------------------------
# Interval coercion edge-cases
# ---------------------------------------------------------------------------


class TestIntervalCoercion:
    def test_for_zero_seconds(self) -> None:
        t = StateTrigger(entity_id="binary_sensor.motion", for_=Interval(seconds=0))
        d = t.to_hass_dict()
        assert d["for"] == {"seconds": 0}

    def test_for_large_duration(self) -> None:
        t = StateTrigger(
            entity_id="binary_sensor.motion",
            for_=Interval(hours=1, minutes=30),
        )
        d = t.to_hass_dict()
        assert d["for"] == {"seconds": 5400}

    def test_numeric_for_from_timedelta(self) -> None:
        t = NumericStateTrigger(
            entity_id="sensor.temperature",
            above=25.0,
            for_=datetime.timedelta(hours=1),
        )
        d = t.to_hass_dict()
        assert d["for"] == {"seconds": 3600}

    def test_sun_offset_zero(self) -> None:
        t = SunTrigger(event="sunrise", offset=Interval(seconds=0))
        d = t.to_hass_dict()
        assert d["offset"] == "0"
