"""MQTT topic-filter matching and validation.

Implements the MQTT 3.1.1 / 5.0 topic-matching rules (section 4.7 of the
spec) independently of any client library so the behavior is table-testable:

- ``+`` matches exactly one topic level (which may be an empty string level).
- ``#`` matches any number of levels **including zero**, and is only valid as
  the last character of the filter, either alone (``#``) or preceded by a
  separator (``sport/#``). ``sport/#`` therefore matches ``sport`` itself.
- Topics beginning with ``$`` (e.g. ``$SYS/...``) are **not** matched by
  filters whose first level is a wildcard (``#`` or ``+/...``), per spec
  section 4.7.2.
- Topic names and filters are case-sensitive and must be at least one
  character long; the null character is forbidden.
"""

from __future__ import annotations

from domovoy.core.services.mqtt.exceptions import DomovoyMqttError


def validate_topic_filter(topic_filter: str) -> None:
    """Raise :class:`DomovoyMqttError` when ``topic_filter`` is not a valid MQTT filter."""
    if not topic_filter:
        msg = "MQTT topic filter must be a non-empty string"
        raise DomovoyMqttError(msg)
    if "\x00" in topic_filter:
        msg = f"MQTT topic filter {topic_filter!r} must not contain the null character"
        raise DomovoyMqttError(msg)

    levels = topic_filter.split("/")
    for index, level in enumerate(levels):
        if "#" in level:
            if level != "#":
                msg = f"MQTT topic filter {topic_filter!r} is invalid: '#' must occupy a whole level"
                raise DomovoyMqttError(msg)
            if index != len(levels) - 1:
                msg = f"MQTT topic filter {topic_filter!r} is invalid: '#' is only allowed as the last level"
                raise DomovoyMqttError(msg)
        elif "+" in level and level != "+":
            msg = f"MQTT topic filter {topic_filter!r} is invalid: '+' must occupy a whole level"
            raise DomovoyMqttError(msg)


def validate_topic_name(topic: str) -> None:
    """Raise :class:`DomovoyMqttError` when ``topic`` is not a valid publish topic.

    Publish topics must not contain wildcards.
    """
    if not topic:
        msg = "MQTT topic must be a non-empty string"
        raise DomovoyMqttError(msg)
    if "\x00" in topic:
        msg = f"MQTT topic {topic!r} must not contain the null character"
        raise DomovoyMqttError(msg)
    if "#" in topic or "+" in topic:
        msg = f"MQTT topic {topic!r} must not contain wildcard characters ('#' or '+'); wildcards are subscribe-only"
        raise DomovoyMqttError(msg)


def topic_matches_filter(topic_filter: str, topic: str) -> bool:
    """Return True when ``topic`` matches ``topic_filter`` per the MQTT spec.

    Assumes the filter has already been validated with
    :func:`validate_topic_filter`; an invalid filter simply never matches.
    """
    if not topic or not topic_filter:
        return False

    filter_levels = topic_filter.split("/")
    topic_levels = topic.split("/")

    # Spec 4.7.2: topics starting with '$' must not match filters whose first
    # level is a wildcard.
    if topic_levels[0].startswith("$") and filter_levels[0] in ("#", "+"):
        return False

    for index, filter_level in enumerate(filter_levels):
        if filter_level == "#":
            # '#' matches the remainder, including zero levels: 'sport/#'
            # matches 'sport'. It must be the last filter level (validated).
            return True

        if index >= len(topic_levels):
            return False

        if filter_level == "+":
            continue

        if filter_level != topic_levels[index]:
            return False

    return len(topic_levels) == len(filter_levels)
