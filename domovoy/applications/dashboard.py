"""Declarations for an app's optional Domovoy web dashboard."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, kw_only=True)
class DashboardField:
    """An explicitly exposed field on the app's dataclass configuration."""

    name: str
    label: str
    kind: Literal["text", "integer", "boolean", "entity", "entities"] = "text"
    domains: tuple[str, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    editable: bool = True


@dataclass(frozen=True, kw_only=True)
class AppDashboard:
    """Settings and runtime data an app wants to show in the web UI."""

    title: str
    fields: tuple[DashboardField, ...] = ()
    entities: tuple[str, ...] = ()
    show_logs: bool = False
