"""Configuration and artifact declarations for the Domovoy web UI."""

from dataclasses import dataclass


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
