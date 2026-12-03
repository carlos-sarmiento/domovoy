"""Configuration and artifact declarations for the Domovoy web UI."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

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


@dataclass(frozen=True, kw_only=True)
class DashboardConfig:
    """Metadata for an exposed dataclass field. The UI infers its control."""

    label: str | None = None
    domains: tuple[str, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    editable: bool = True


@dataclass(frozen=True, kw_only=True)
class DashboardArtifact:
    """A Home Assistant entity displayed without editing controls."""

    entity_id: str
    label: str | None = None


@dataclass(frozen=True, kw_only=True)
class AppDashboard:
    title: str
    show_logs: bool = False
