# Domovoy example: thermostat schedule
# What it does: applies weekday morning/evening setpoints while an away-mode
# helper is off.
# Entities you need:
# - climate.your_thermostat: thermostat to control
# - input_boolean.your_away_mode: "on" while the house is away/vacation
# Config values to change: entity IDs, setpoints, times, and days lists below.
# Run with: domovoy run-app examples/thermostat_schedule_apps.py
# Or copy into your configured app_path and run: domovoy validate

from __future__ import annotations

from dataclasses import dataclass

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app
from domovoy.plugins.callbacks.conditions import StateIs
from domovoy.plugins.hass.domains import ClimateEntity, InputBooleanEntity


@dataclass(kw_only=True)
class ThermostatScheduleConfig(AppConfigBase):
    thermostat: ClimateEntity
    away_mode: InputBooleanEntity
    weekday_morning_time: str = "06:30"
    weekday_evening_time: str = "22:00"
    morning_temperature: float = 70.0
    evening_temperature: float = 66.0


class ThermostatSchedule(AppBase[ThermostatScheduleConfig]):
    async def initialize(self) -> None:
        not_away = StateIs(self.config.away_mode, "off")
        guarded = {"when": not_away}
        self.callbacks.run_daily(
            self._set_morning_temperature,
            self.config.weekday_morning_time,
            days=["mon", "tue", "wed", "thu", "fri"],
            **guarded,
        )
        self.callbacks.run_daily(
            self._set_evening_temperature,
            self.config.weekday_evening_time,
            days=["mon", "tue", "wed", "thu", "fri"],
            **guarded,
        )

    async def _set_morning_temperature(self) -> None:
        await self.hass.call_service(
            "climate.set_temperature",
            entity_id=self.config.thermostat,
            temperature=self.config.morning_temperature,
            hvac_mode="heat",
        )

    async def _set_evening_temperature(self) -> None:
        await self.hass.call_service(
            "climate.set_temperature",
            entity_id=self.config.thermostat,
            temperature=self.config.evening_temperature,
            hvac_mode="heat",
        )


register_app(
    app_class=ThermostatSchedule,
    app_name="thermostat_schedule",
    config=ThermostatScheduleConfig(
        thermostat=ClimateEntity("climate.your_thermostat"),
        away_mode=InputBooleanEntity("input_boolean.your_away_mode"),
    ),
)
