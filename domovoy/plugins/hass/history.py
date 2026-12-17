"""Typed dataclasses for HA recorder history and long-term statistics.

These are thin parse-once wrappers around the HA WebSocket responses for:
  - ``history/history_during_period``   → list of :class:`HistoricalState` per entity
  - ``recorder/statistics_during_period`` → list of :class:`StatRow` per statistic id
  - ``recorder/get_statistics_metadata``  → dict of :class:`StatisticMetadata`

All timestamps are parsed to :class:`datetime.datetime` (UTC-aware).
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any


def _parse_dt(value: datetime.datetime | str) -> datetime.datetime:
    """Parse a timestamp from a HA recorder response into an aware UTC datetime.

    HA can send:
      - a ``datetime.datetime`` already (when ``parse_datetimes=True`` in the WS API), or
      - an ISO-8601 string such as ``"2024-03-15T10:30:00+00:00"`` or
        ``"2024-03-15T10:30:00.123456+00:00"``.

    Returns a UTC-aware :class:`datetime.datetime` in all cases.
    """
    if isinstance(value, datetime.datetime):
        return value.astimezone(datetime.UTC) if value.tzinfo is not None else value.replace(tzinfo=datetime.UTC)
    # Parse ISO string
    parsed = datetime.datetime.fromisoformat(value)
    return parsed.astimezone(datetime.UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.UTC)


@dataclass(frozen=True)
class HistoricalState:
    """A single state-change record from the HA recorder history.

    Returned by :meth:`HassPlugin.get_history` and :meth:`HassPlugin.get_history_list`.

    Attributes:
        state:        The entity state value at ``last_changed`` (may be ``"unavailable"``
                      or ``"unknown"``).
        last_changed: When the state value changed.
        last_updated: When the state or attributes were last updated (may differ from
                      ``last_changed`` when only attributes changed and ``minimal=False``).
        attributes:   Full attribute dict when ``minimal=False``; empty when ``minimal=True``
                      (minimises payload size — HA omits attribute data from minimal responses).
        context:      Raw HA context dict; included only when ``minimal=False``.

    """

    state: str
    last_changed: datetime.datetime
    last_updated: datetime.datetime
    attributes: dict[str, Any] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HistoricalState:
        """Parse a single state dict from a ``history/history_during_period`` response."""
        return cls(
            state=str(data.get("s", data.get("state", ""))),
            last_changed=_parse_dt(data.get("lc", data.get("lu", data.get("last_changed", "")))),
            last_updated=_parse_dt(data.get("lu", data.get("last_updated", data.get("lc", "")))),
            attributes=dict(data.get("a", data.get("attributes", {}))),
            context=dict(data.get("c", data.get("context", {}))),
        )


# Valid period strings for ``recorder/statistics_during_period``.
StatPeriod = str  # "5minute" | "hour" | "day" | "week" | "month"


@dataclass(frozen=True)
class StatRow:
    """One bucket from a ``recorder/statistics_during_period`` response.

    All numeric fields are ``None`` when the bucket has no data for that kind
    (e.g. a sensor without a ``sum`` configured will never produce a non-None
    ``sum``).

    Attributes:
        start:  Bucket start time (UTC-aware).
        end:    Bucket end time (UTC-aware); may be ``None`` on older HA versions.
        mean:   Average value over the bucket.
        min:    Minimum value.
        max:    Maximum value.
        sum:    Running total (energy sensors, pulse counters, …).
        state:  Last-known state value at the end of the bucket.
        change: Difference between the first and last sample in the bucket.

    """

    start: datetime.datetime
    end: datetime.datetime | None
    mean: float | None
    min: float | None
    max: float | None
    sum: float | None
    state: float | None
    change: float | None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StatRow:
        """Parse a single statistics bucket dict from a ``recorder/statistics_during_period`` response."""

        def _opt_float(key: str) -> float | None:
            v = data.get(key)
            return float(v) if v is not None else None

        return cls(
            start=_parse_dt(data["start"]),
            end=_parse_dt(data["end"]) if data.get("end") is not None else None,
            mean=_opt_float("mean"),
            min=_opt_float("min"),
            max=_opt_float("max"),
            sum=_opt_float("sum"),
            state=_opt_float("state"),
            change=_opt_float("change"),
        )


@dataclass(frozen=True)
class StatisticMetadata:
    """Metadata for a statistic series from ``recorder/get_statistics_metadata``.

    Attributes:
        statistic_id:   Full statistic id (entity_id or custom id like ``"sensor:my_stat"``).
        name:           Human-readable display name (may be ``None``).
        source:         Which integration owns this statistic (e.g. ``"recorder"``).
        unit_of_measurement: Unit string as stored (may differ from the entity's current unit).
        has_mean:       True if the statistic series tracks a mean.
        has_sum:        True if the statistic series tracks a running sum (energy, water, …).

    """

    statistic_id: str
    name: str | None
    source: str
    unit_of_measurement: str | None
    has_mean: bool
    has_sum: bool

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StatisticMetadata:
        """Parse a metadata entry from the ``recorder/get_statistics_metadata`` response."""
        return cls(
            statistic_id=str(data["statistic_id"]),
            name=data.get("name") or None,
            source=str(data.get("source", "")),
            unit_of_measurement=data.get("unit_of_measurement") or None,
            has_mean=bool(data.get("has_mean", False)),
            has_sum=bool(data.get("has_sum", False)),
        )
