"""Regression tests for typed-state correctness.

Covers:
- get_target_type() returns concrete type for select/untyped domains
- datetime coercion scoped to known date keys only
- datetime.date branch in parse_state_for_type_implementation
- EntityID raises descriptive error for malformed IDs (no dot)
- EntityID.__eq__ compares _entity_id values, not hashes
- domain type check cached per (class, domain)
- parse_state returns int for integer strings
- ServEntBinarySensor.get_state is synchronous
"""
from __future__ import annotations

import datetime
import inspect
from typing import Any, cast

import pytest

from domovoy.core.utils import parse_state
from domovoy.plugins.hass.domains import (
    AutomationEntity,
    SelectEntity,
    SensorEntity,
)
from domovoy.plugins.hass.entity_id import EntityID
from domovoy.plugins.hass.exceptions import HassApiInvalidValueError
from domovoy.plugins.hass.parsing import parse_message
from domovoy.plugins.servents.entities import ServEntBinarySensor


# ---------------------------------------------------------------------------
# parse_state must return int for integer-valued strings
# ---------------------------------------------------------------------------


def test_parse_state_returns_int_for_integer_string() -> None:
    result = parse_state("5")
    assert result == 5
    assert isinstance(result, int), f"Expected int, got {type(result)}"


def test_parse_state_returns_float_for_float_string() -> None:
    result = parse_state("3.14")
    assert result == pytest.approx(3.14)
    assert isinstance(result, float)


def test_parse_state_returns_str_for_non_numeric() -> None:
    result = parse_state("hello")
    assert result == "hello"
    assert isinstance(result, str)


def test_parse_state_int_has_priority_over_float() -> None:
    # "42" should come back as int, not 42.0
    result = parse_state("42")
    assert isinstance(result, int)
    assert result == 42


# ---------------------------------------------------------------------------
# EntityID rejects IDs without a dot
# ---------------------------------------------------------------------------


def test_entity_id_raises_on_missing_dot() -> None:
    with pytest.raises(HassApiInvalidValueError, match="domain"):
        EntityID("nodot")


def test_entity_id_raises_on_empty_string() -> None:
    with pytest.raises(HassApiInvalidValueError):
        EntityID("")


def test_entity_id_accepts_valid_id() -> None:
    eid = EntityID("light.living_room")
    assert str(eid) == "light.living_room"


# ---------------------------------------------------------------------------
# EntityID.__eq__ compares string values, not hashes
# ---------------------------------------------------------------------------


def test_entity_id_eq_same_string() -> None:
    a = EntityID("light.a")
    b = EntityID("light.a")
    assert a == b


def test_entity_id_eq_different_string() -> None:
    a = EntityID("light.a")
    b = EntityID("light.b")
    assert a != b


def test_entity_id_eq_different_class_same_id() -> None:
    # A LightEntity and a bare EntityID with the same string should still compare equal
    # (they share the same _entity_id)
    from domovoy.plugins.hass.domains import LightEntity

    light = LightEntity("light.test")
    generic = EntityID("light.test")
    assert light == generic


# ---------------------------------------------------------------------------
# get_target_type() for untyped and generic-param domains
# ---------------------------------------------------------------------------


def test_get_target_type_untyped_returns_str() -> None:
    # AutomationEntity(EntityID) — no type argument at class level
    eid = AutomationEntity("automation.my_auto")
    result = eid.get_target_type()
    assert result is str, f"Expected str, got {result!r}"


def test_get_target_type_select_entity_returns_str() -> None:
    # SelectEntity[TSelectOptions] — TypeVar with default str
    eid = SelectEntity("select.my_select")
    result = eid.get_target_type()
    # Should be str (the TypeVar default) rather than the TypeVar itself
    assert result is str, f"Expected str, got {result!r}"


def test_get_target_type_typed_entity_returns_concrete() -> None:
    from domovoy.plugins.hass.domains import LightEntity

    eid = LightEntity("light.test")
    result = eid.get_target_type()
    # LightEntity(EntityID[bool]) → should return bool
    assert result is bool, f"Expected bool, got {result!r}"


# ---------------------------------------------------------------------------
# datetime.date branch — parse_state_typed for date sensors
# ---------------------------------------------------------------------------


def _make_entity_state(
    entity_id_obj: EntityID,
    state_value: object,
    *,
    device_class: str | None = None,
    state_class: str | None = None,
) -> object:
    """Create a minimal EntityState-like object for testing parse_state_typed."""
    from unittest.mock import MagicMock

    full_state = MagicMock()
    full_state.entity_id = entity_id_obj
    full_state.state = state_value
    attrs: dict[str, object] = {}
    if device_class is not None:
        attrs["device_class"] = device_class
    if state_class is not None:
        attrs["state_class"] = state_class
    full_state.attributes = attrs
    return full_state


def test_parse_state_typed_date_sensor_from_string() -> None:
    sensor = SensorEntity("sensor.my_date_sensor")
    full_state = _make_entity_state(sensor, "2024-06-15", device_class="date")
    result = sensor.parse_state_typed(full_state)  # type: ignore
    assert isinstance(result, datetime.date)
    assert result == datetime.date(2024, 6, 15)


def test_parse_state_typed_date_sensor_from_datetime() -> None:
    # The date-parsing bug causes the raw state to arrive as datetime.datetime — we must still return date
    sensor = SensorEntity("sensor.my_date_sensor")
    dt = datetime.datetime(2024, 6, 15, 0, 0, 0)
    full_state = _make_entity_state(sensor, dt, device_class="date")
    result = sensor.parse_state_typed(full_state)  # type: ignore
    assert isinstance(result, datetime.date)
    assert result == datetime.date(2024, 6, 15)


def test_parse_state_typed_select_returns_str() -> None:
    # After the select-routing fix, SelectEntity should route to str and return the state as-is
    select = SelectEntity("select.my_select")
    full_state = _make_entity_state(select, "option_a")
    result = select.parse_state_typed(full_state)  # type: ignore
    assert result == "option_a"
    assert isinstance(result, str)


def test_parse_state_typed_automation_returns_str() -> None:
    auto = AutomationEntity("automation.my_rule")
    full_state = _make_entity_state(auto, "on")
    result = auto.parse_state_typed(full_state)  # type: ignore
    # get_target_type → str → str(state) = "on"
    assert result == "on"
    assert isinstance(result, str)


# ---------------------------------------------------------------------------
# Date parsing (revised): full timestamps are unambiguous and coerce EVERYWHERE
# (convenience); bare dates are ambiguous (version strings, text values) and
# coerce only under known datetime keys.
# ---------------------------------------------------------------------------


def test_parse_message_coerces_full_timestamp_in_state() -> None:
    """A state that is a full ISO timestamp is auto-parsed to datetime."""
    raw = '{"type": "result", "id": 1, "success": true, "result": {"entity_id": "sensor.last_seen", "state": "2026-07-02T16:11:55+00:00", "attributes": {}}}'
    msg = parse_message(raw, parse_datetimes=True)
    assert isinstance(msg, dict)
    result = cast("dict[str, Any]", msg["result"])
    assert isinstance(result["state"], datetime.datetime)
    assert result["state"].tzinfo is not None


def test_parse_message_coerces_naive_full_timestamp_in_state() -> None:
    """input_datetime states like '2026-07-02 16:11:55' parse (naive, as HA sends them)."""
    raw = '{"result": {"state": "2026-07-02 16:11:55"}}'
    msg = parse_message(raw, parse_datetimes=True)
    result = cast("dict[str, Any]", msg["result"])
    assert isinstance(result["state"], datetime.datetime)


def test_parse_message_preserves_date_string_in_state() -> None:
    """A text sensor whose value is '2024-01-01' must stay as a string."""
    raw = '{"type": "result", "id": 1, "success": true, "result": {"entity_id": "input_text.date", "state": "2024-01-01", "attributes": {}, "last_changed": "2024-01-01T00:00:00+00:00", "last_updated": "2024-01-01T00:00:00+00:00"}}'
    msg = parse_message(raw, parse_datetimes=True)
    assert isinstance(msg, dict)
    result = cast("dict[str, Any]", msg["result"])
    # state must remain a string
    assert result["state"] == "2024-01-01"
    assert isinstance(result["state"], str)
    # but last_changed and last_updated must be coerced
    assert isinstance(result["last_changed"], datetime.datetime)
    assert isinstance(result["last_updated"], datetime.datetime)


def test_parse_message_preserves_date_string_in_attribute() -> None:
    """Attributes with date-like string values must stay as strings."""
    raw = '{"type": "event", "event": {"data": {"new_state": {"state": "active", "attributes": {"version": "2024-01-01", "last_changed": "2024-06-01T12:00:00+00:00"}}}}}'
    msg = parse_message(raw, parse_datetimes=True)
    event = cast("dict[str, Any]", msg["event"])
    data = cast("dict[str, Any]", event["data"])
    new_state = cast("dict[str, Any]", data["new_state"])
    attributes = cast("dict[str, Any]", new_state["attributes"])
    assert attributes["version"] == "2024-01-01"
    assert isinstance(attributes["version"], str)
    # The nested last_changed under attributes should also be coerced (it's a known key)
    assert isinstance(attributes["last_changed"], datetime.datetime)


def test_parse_message_warns_once_per_source_on_uncoerced_bare_date() -> None:
    """Bare dates outside datetime keys warn once per (entity, key), naming the entity."""
    from unittest.mock import MagicMock, patch

    from domovoy.plugins.hass import parsing as parsing_module

    parsing_module._warned_bare_date_sources.clear()  # noqa: SLF001
    mock_log = MagicMock()

    with patch.object(parsing_module, "_logcore", mock_log):
        raw = (
            '{"result": {"entity_id": "input_text.some_date", "state": "2024-01-01",'
            ' "attributes": {"version": "2024-01-01"}}}'
        )
        parse_message(raw, parse_datetimes=True)
        # Second message with the same entity and keys must not warn again.
        parse_message(raw, parse_datetimes=True)
        # Same keys from a DIFFERENT entity must warn (per-source dedup).
        raw_other = '{"result": {"entity_id": "sensor.other", "state": "2024-01-01", "attributes": {}}}'
        parse_message(raw_other, parse_datetimes=True)

    assert mock_log.warning.call_count == 3, "one per (entity, key): 2 for input_text, 1 for sensor.other"
    warned = {(call.kwargs["entity_id"], call.kwargs["key"]) for call in mock_log.warning.call_args_list}
    assert warned == {
        ("input_text.some_date", "state"),
        ("input_text.some_date", "version"),
        ("sensor.other", "state"),
    }


def test_parse_message_coerces_bare_date_state_of_input_datetime() -> None:
    """input_datetime states are dates by HA schema — bare dates coerce, no warning."""
    from unittest.mock import MagicMock, patch

    from domovoy.plugins.hass import parsing as parsing_module

    parsing_module._warned_bare_date_sources.clear()  # noqa: SLF001
    mock_log = MagicMock()

    with patch.object(parsing_module, "_logcore", mock_log):
        raw = '{"result": {"entity_id": "input_datetime.pto_start", "state": "2025-03-17", "attributes": {}}}'
        msg = parse_message(raw, parse_datetimes=True)

    result = cast("dict[str, Any]", msg["result"])
    assert isinstance(result["state"], datetime.datetime)
    assert result["state"] == datetime.datetime(2025, 3, 17)  # noqa: DTZ001
    mock_log.warning.assert_not_called()

    # A text entity with the same shaped state must still stay a string.
    raw_text = '{"result": {"entity_id": "input_text.version", "state": "2025-03-17", "attributes": {}}}'
    msg = parse_message(raw_text, parse_datetimes=True)
    result = cast("dict[str, Any]", msg["result"])
    assert isinstance(result["state"], str)


def test_parse_message_does_not_warn_for_coerced_or_non_date_values() -> None:
    """No warning for datetime-key bare dates (still coerced) or plain strings."""
    from unittest.mock import MagicMock, patch

    from domovoy.plugins.hass import parsing as parsing_module

    parsing_module._warned_bare_date_sources.clear()  # noqa: SLF001
    mock_log = MagicMock()

    with patch.object(parsing_module, "_logcore", mock_log):
        raw = '{"datetime": "2024-01-01", "state": "on", "ts": "2026-07-02T16:11:55+00:00"}'
        parse_message(raw, parse_datetimes=True)

    mock_log.warning.assert_not_called()


def test_parse_message_no_coerce_when_disabled() -> None:
    """parse_datetimes=False must not coerce anything."""
    raw = '{"last_changed": "2024-01-01T00:00:00+00:00"}'
    msg = parse_message(raw, parse_datetimes=False)
    last_changed = msg["last_changed"]
    assert isinstance(last_changed, str)
    assert last_changed == "2024-01-01T00:00:00+00:00"


# ---------------------------------------------------------------------------
# ServEntBinarySensor.get_state must be synchronous
# ---------------------------------------------------------------------------


def test_servent_binary_sensor_get_state_is_not_async() -> None:
    assert not inspect.iscoroutinefunction(ServEntBinarySensor.get_state), (
        "ServEntBinarySensor.get_state must not be async"
    )


def test_servent_binary_sensor_has_is_on_and_is_off() -> None:
    assert hasattr(ServEntBinarySensor, "is_on")
    assert hasattr(ServEntBinarySensor, "is_off")
    assert not inspect.iscoroutinefunction(ServEntBinarySensor.is_on)
    assert not inspect.iscoroutinefunction(ServEntBinarySensor.is_off)


# ---------------------------------------------------------------------------
# Domain type check is cached per (class, domain)
# ---------------------------------------------------------------------------


def test_domain_check_cache_populated_after_instantiation() -> None:
    # Reset cache state — other tests may have already populated it
    EntityID._EntityID__domain_check_cache.clear()  # type: ignore[attr-defined]

    eid = EntityID("light.test_cache")
    # Cache should only be populated for non-base EntityID instances
    assert (EntityID, "light") not in EntityID._EntityID__domain_check_cache  # type: ignore[attr-defined]

    # Now instantiate a typed subclass — the cache should be populated
    from domovoy.plugins.hass.domains import LightEntity

    light = LightEntity("light.cache_test")
    assert (LightEntity, "light") in EntityID._EntityID__domain_check_cache  # type: ignore[attr-defined]
    assert EntityID._EntityID__domain_check_cache[(LightEntity, "light")] is True  # type: ignore[attr-defined]

    # Second instantiation should not redo the check (we can't easily observe the import
    # not being called again, but the cache key is present before the call)
    light2 = LightEntity("light.cache_test_2")
    assert light2 is not None
