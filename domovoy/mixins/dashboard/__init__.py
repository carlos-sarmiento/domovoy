"""A mixin that serves a web dashboard for an app's settings, entities and logs."""

from .declarations import (
    AppDashboard,
    DashboardArtifact,
    DashboardConfig,
    DashboardHistoryActivity,
    DashboardHistoryChart,
    DashboardHistoryFunction,
    DashboardHistorySample,
    DashboardHistorySeries,
    WeeklySetpoint,
    parse_cron,
    setpoint_rule,
    validate_weekly_setpoints,
)
from .mixin import DashboardMixin
from .web import DashboardServer, DashboardServerConfig, get_dashboard_server, set_dashboard_server

__all__ = [
    "AppDashboard",
    "DashboardArtifact",
    "DashboardConfig",
    "DashboardHistoryActivity",
    "DashboardHistoryChart",
    "DashboardHistoryFunction",
    "DashboardHistorySample",
    "DashboardHistorySeries",
    "DashboardMixin",
    "DashboardServer",
    "DashboardServerConfig",
    "WeeklySetpoint",
    "get_dashboard_server",
    "parse_cron",
    "set_dashboard_server",
    "setpoint_rule",
    "validate_weekly_setpoints",
]
