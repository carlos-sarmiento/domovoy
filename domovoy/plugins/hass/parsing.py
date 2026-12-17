from __future__ import annotations

import datetime
import re
from typing import TypeVar

import meteorjson as json
from websockets.typing import Data

from domovoy.core.logging import get_logger

from .exceptions import (
    HassApiParseError,
)
from .types import EntityID, HassData

# Full timestamps (date + time-of-day) are unambiguous: no version string,
# label, or text-sensor value looks like "2026-07-02T16:11:55+00:00", so they
# are auto-coerced EVERYWHERE to keep Domovoy's convenience promise.
# Bare dates ("2024-01-01") are the ambiguous case: they collide with
# version strings and text values and parse to hazardous naive-midnight
# datetimes — those are only coerced under keys that are schematically
# datetimes in the HA protocol.
_full_timestamp_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_bare_date_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Domains whose STATE is guaranteed by Home Assistant to be a date or
# datetime, so a bare-date state there is unambiguous and safely coerced.
# (Sensors are excluded: their date-ness depends on device_class, which the
# typed entity layer handles; a bare sensor state may be plain text.)
_DATE_STATE_DOMAINS: frozenset[str] = frozenset({"input_datetime"})

# Keys that carry semantic datetime values in the HA WebSocket protocol; under
# these, even bare dates are coerced (e.g. all-day calendar events).
_DATETIME_KEYS: frozenset[str] = frozenset(
    {
        "last_changed",
        "last_updated",
        "last_reported",
        "context",
        "timefired",
        "time_fired",
        # Standard key for timestamps in HA weather forecasts, calendar events
        # and similar attribute payloads.
        "datetime",
    },
)

T = TypeVar("T")

_logcore = get_logger("hass_parsing")

# Visibility into the date-parsing behavior gap: bare-date strings that the
# pre-remediation parser would have silently coerced to naive-midnight
# datetimes now stay strings. Warn once per (entity_id, key) so app authors
# can find call sites that relied on the old coercion — the entity_id is
# taken from the nearest enclosing state object in the message. Bounded so a
# pathological payload cannot grow this without limit.
_warned_bare_date_sources: set[tuple[str, str]] = set()
_MAX_WARNED_SOURCES = 500


def _warn_bare_date_gap(key: str, value: str, entity_id: str) -> None:
    source = (entity_id, key)
    if source in _warned_bare_date_sources or len(_warned_bare_date_sources) >= _MAX_WARNED_SOURCES:
        return
    _warned_bare_date_sources.add(source)
    _logcore.warning(
        "Bare date string '{value}' under key '{key}' (entity: {entity_id}) is no longer "
        "auto-parsed to a datetime (pre-remediation behavior). It now stays a str. "
        "If your app expects a datetime here, parse it explicitly with "
        "datetime.date.fromisoformat(). This is warned once per entity and key.",
        value=value,
        key=key,
        entity_id=entity_id or "<unknown>",
    )


def __decode_response(
    msg: T,
    *,
    _coerce_bare_dates: bool = False,
    _context_key: str = "",
    _context_entity: str = "",
) -> T:
    if isinstance(msg, dict):
        # HA state objects (and event new_state/old_state payloads) carry
        # entity_id next to state/attributes — remember the nearest one so
        # bare-date warnings can name their source entity.
        raw_entity = msg.get("entity_id")
        entity = raw_entity if isinstance(raw_entity, str) else _context_entity
        for key, value in msg.items():
            # Bare dates are only coerced under known datetime keys, plus the
            # state of domains whose state is a date/time BY SCHEMA (HA
            # enforces it), so a bare date there is never a text collision.
            coerce_bare = key in _DATETIME_KEYS or (
                key == "state" and entity.partition(".")[0] in _DATE_STATE_DOMAINS
            )
            # Full timestamps are coerced everywhere (see pattern comments above).
            msg[key] = __decode_response(
                value,
                _coerce_bare_dates=coerce_bare,
                _context_key=key,
                _context_entity=entity,
            )
        return msg

    if isinstance(msg, list):
        return [  # type: ignore
            __decode_response(
                x,
                _coerce_bare_dates=_coerce_bare_dates,
                _context_key=_context_key,
                _context_entity=_context_entity,
            )
            for x in msg
        ]

    if isinstance(msg, str):
        if _full_timestamp_pattern.match(msg) or (_coerce_bare_dates and _bare_date_pattern.match(msg)):
            try:
                return datetime.datetime.fromisoformat(msg)  # type: ignore
            except (ValueError, TypeError):
                return msg
        if not _coerce_bare_dates and _bare_date_pattern.match(msg):
            _warn_bare_date_gap(_context_key, msg, _context_entity)

    return msg


def parse_message(message: Data, *, parse_datetimes: bool) -> HassData:
    if not isinstance(message, str):
        raise HassApiParseError("Invalid message received from Home Assistant")

    msg = json.loads(message)

    if isinstance(msg, list):
        _logcore.error("Received a message from Hass which is a list")

    if parse_datetimes:
        return __decode_response(msg)  # type: ignore

    return msg  # type: ignore


def default(obj: object) -> str:
    if isinstance(obj, EntityID):
        return str(obj)

    raise TypeError


def encode_message(message: HassData) -> bytes:
    try:
        return json.dumps(message, default=default)
    except TypeError as e:
        raise HassApiParseError(e) from e
