"""Configuration and artifact declarations for the Domovoy web UI."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from re import fullmatch
from typing import TYPE_CHECKING, TypedDict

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
    temperature: float


def validate_weekly_setpoints(value: object) -> list[WeeklySetpoint]:
    """Validate one local wall-clock setpoint per weekday and minute."""
    message = "Use up to 100 schedule rows with a weekday, HH:MM time and numeric temperature."
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError(message)
    slots: dict[tuple[int, str], WeeklySetpoint] = {}
    for row in value:
        if not isinstance(row, dict) or row.keys() != {"weekday", "time", "temperature"}:
            raise ValueError(message)
        day, at, temperature = row["weekday"], row["time"], row["temperature"]
        if (
            type(day) is not int
            or not 0 <= day <= 6
            or not isinstance(at, str)
            or not fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at)
            or type(temperature) not in {int, float}
            or abs(temperature) > 1000
            or not isfinite(temperature)
        ):
            raise ValueError(message)
        if (day, at) in slots:
            raise ValueError("Each day and time can appear only once.")
        slots[day, at] = {"weekday": day, "time": at, "temperature": float(temperature)}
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


@dataclass(frozen=True, kw_only=True)
class DashboardArtifact:
    """A Home Assistant entity displayed without editing controls."""

    entity_id: str
    label: str | None = None


@dataclass(frozen=True, kw_only=True)
class AppDashboard:
    title: str
    show_logs: bool = False
