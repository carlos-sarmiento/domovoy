"""Declarations an app uses to describe its dashboard: exposed settings, artifacts and history charts."""

from __future__ import annotations

from dataclasses import dataclass
from re import fullmatch
from typing import TYPE_CHECKING, NotRequired, TypedDict

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence


@dataclass(frozen=True, kw_only=True)
class DashboardHistorySample:
    """An entity state and its recorded attributes at a Unix timestamp."""

    timestamp: float
    state: str
    attributes: Mapping[str, object]


@dataclass(frozen=True, kw_only=True)
class DashboardHistorySeries:
    """A numeric trace. A None value breaks the trace until the next sample."""

    label: str
    points: Sequence[tuple[float, float | None]]


@dataclass(frozen=True, kw_only=True)
class DashboardHistoryActivity:
    """A state lane with active, inactive and unknown intervals."""

    label: str
    points: Sequence[tuple[float, bool | None]]
    inactive_label: str = "Inactive"


@dataclass(frozen=True, kw_only=True)
class DashboardHistoryChart:
    series: Sequence[DashboardHistorySeries]
    activity: DashboardHistoryActivity | None = None
    unit: str = ""


type DashboardHistoryFunction = Callable[[Sequence[DashboardHistorySample]], DashboardHistoryChart]


class WeeklySetpoint(TypedDict):
    enabled: NotRequired[bool]
    name: NotRequired[str]
    cron: NotRequired[str]
    weekday: NotRequired[int]
    time: NotRequired[str]
    temperature: NotRequired[float]
    targets: NotRequired[dict[str, float]]


def _temperature(value: object) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not -1000 <= value <= 1000:
        raise ValueError("Enter a numeric target temperature.")
    return float(value)


def setpoint_rule(row: WeeklySetpoint) -> tuple[str, int | None, tuple[int, ...]]:
    """Return HH:MM, optional month day and Python weekdays (empty means any)."""
    if "cron" not in row:
        day, at = row.get("weekday"), row.get("time")
        if (
            not isinstance(day, int)
            or isinstance(day, bool)
            or not 0 <= day <= 6
            or not isinstance(at, str)
            or not fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at)
        ):
            raise ValueError("Use weekday 0-6 and HH:MM time.")
        return at, None, (day,)
    return parse_cron(row["cron"])


def parse_cron(cron: object) -> tuple[str, int | None, tuple[int, ...]]:
    """Parse a fixed-time daily, weekly or monthly picker expression."""
    if not isinstance(cron, str):
        raise ValueError("Expected a cron expression.")  # noqa: TRY004 - dashboard validation errors use ValueError
    match = fullmatch(
        r"([0-5]?[0-9]) ([01]?[0-9]|2[0-3]) (\*|[1-9]|[12][0-9]|3[01]) \* (\*|[0-6](?:,[0-6]){0,6})",
        cron,
    )
    if not match or (match[3] != "*" and match[4] != "*"):
        raise ValueError("Choose a time and repeat daily, on selected weekdays or on a day of the month.")
    minute, hour, date, week = match.groups()
    days = () if week == "*" else tuple(sorted({(int(n) + 6) % 7 for n in week.split(",")}))
    return f"{int(hour):02}:{int(minute):02}", None if date == "*" else int(date), days


def validate_weekly_setpoints(
    value: object,
    entities: set[str] | None = None,
) -> list[WeeklySetpoint]:
    """Accept cron picker rules and existing weekly setpoints."""
    message = "Use up to 100 schedule rows with a recurrence and at least one setpoint."
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError(message)
    slots: dict[tuple[str, int | None, tuple[int, ...]], WeeklySetpoint] = {}
    for row in value:
        if not isinstance(row, dict) or (row.keys() - {"name", "enabled"}) not in (
            {"weekday", "time", "temperature"},
            {"weekday", "time", "targets"},
            {"cron", "temperature"},
            {"cron", "targets"},
        ):
            raise ValueError(message)
        entry: WeeklySetpoint = (
            {"cron": row["cron"]} if "cron" in row else {"weekday": row["weekday"], "time": row["time"]}
        )
        if "enabled" in row:
            if not isinstance(row["enabled"], bool):
                raise ValueError("Schedule enabled must be true or false.")
            entry["enabled"] = row["enabled"]
        name = row.get("name", "")
        if not isinstance(name, str) or len(name) > 100 or len(name.splitlines()) > 1:
            raise ValueError("Use a single line of up to 100 characters for the schedule name.")
        if name.strip():
            entry["name"] = name.strip()
        rule = setpoint_rule(entry)
        if rule in slots:
            raise ValueError("Combine targets for the same schedule and time in one row.")
        if "temperature" in row:
            entry["temperature"] = _temperature(row["temperature"])
        else:
            targets = row["targets"]
            if (
                not isinstance(targets, dict)
                or not targets
                or any(
                    not isinstance(entity, str)
                    or not fullmatch(r"climate\.[a-z0-9_]+", entity)
                    or (entities is not None and entity not in entities)
                    for entity in targets
                )
            ):
                raise ValueError("Choose at least one configured thermostat for each schedule row.")
            entry["targets"] = {entity: _temperature(temp) for entity, temp in targets.items()}
        slots[rule] = entry
    return list(slots.values())


@dataclass(frozen=True, kw_only=True)
class DashboardConfig:
    """Metadata for an exposed dataclass field. The UI infers its control."""

    label: str | None = None
    domains: tuple[str, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    editable: bool = True
    cron: bool = False
    weekly_setpoints: bool = False
    setpoint_entities_from: tuple[str, str] | None = None


@dataclass(frozen=True, kw_only=True)
class DashboardArtifact:
    """A Home Assistant entity displayed without editing controls."""

    entity_id: str
    label: str | None = None


@dataclass(frozen=True, kw_only=True)
class AppDashboard:
    """How an app appears on the dashboard. The title defaults to the app name."""

    title: str | None = None
    show_logs: bool = False
