# Domovoy example: entity dashboard
# What it does: creates a small Home Assistant dashboard surface from Domovoy:
# a status sensor, an enable switch, and a mode select.
# Entities you need: Home Assistant with the ServEnts integration installed.
# Config values to change: ServEnt IDs, display names, and mode options below.
# Run with: domovoy run-app examples/entity_dashboard_apps.py
# Or copy into your configured app_path and run: domovoy validate

from __future__ import annotations

from domovoy.applications import AppBase, EmptyAppConfig
from domovoy.applications.registration import register_app
from domovoy.plugins.servents.descriptors import ServEntSelectDef, ServEntSensorDef, ServEntSwitchDef


class EntityDashboard(AppBase[EmptyAppConfig]):
    status = ServEntSensorDef("status", "Example Status", default_state="starting")
    enabled = ServEntSwitchDef(
        "enabled",
        "Example Enabled",
        default_state=True,
        on_change="on_enabled_changed",
    )
    mode = ServEntSelectDef(
        "mode",
        "Example Mode",
        ["home", "away", "sleep"],
        default_state="home",
        on_change="on_mode_changed",
    )

    async def initialize(self) -> None:
        await self.status.set_to("ready")

    async def on_enabled_changed(self, new: object, old: object) -> None:
        await self.status.set_to(f"enabled changed from {old} to {new}")

    async def on_mode_changed(self, new: object, old: object) -> None:
        await self.status.set_to(f"mode changed from {old} to {new}")


register_app(
    app_class=EntityDashboard,
    app_name="entity_dashboard",
    config=EmptyAppConfig(),
)
