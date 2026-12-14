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
    weekday: int
    time: str
    temperature: NotRequired[float]
    targets: NotRequired[dict[str, float]]


def _temperature(value: object) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not -1000 <= value <= 1000:
        raise ValueError("Enter a numeric target temperature.")
    return float(value)


def validate_weekly_setpoints(
    value: object,
    entities: set[str] | None = None,
) -> list[WeeklySetpoint]:
    """Validate a local weekly schedule, including existing broadcast setpoints."""
    message = "Use up to 100 schedule rows with a weekday, HH:MM time and at least one setpoint."
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError(message)
    slots: dict[tuple[int, str], WeeklySetpoint] = {}
    for row in value:
        if not isinstance(row, dict) or row.keys() not in (
            {"weekday", "time", "temperature"},
            {"weekday", "time", "targets"},
        ):
            raise ValueError(message)
        day, at = row["weekday"], row["time"]
        if (
            not isinstance(day, int)
            or isinstance(day, bool)
            or not 0 <= day <= 6
            or not isinstance(at, str)
            or not fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at)
        ):
            raise ValueError(message)
        if (day, at) in slots:
            raise ValueError("Each day and time can appear only once.")
        entry: WeeklySetpoint = {"weekday": day, "time": at}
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
        slots[day, at] = entry
    return list(slots.values())


@dataclass(frozen=True, kw_only=True)
class DashboardConfig:
    """Metadata for an exposed dataclass field. The UI infers its control."""

    label: str | None = None
    domains: tuple[str, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    editable: bool = True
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
