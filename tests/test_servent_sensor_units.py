"""Tests for unit/device_class validation and SensorUnits ergonomics.

Covers:
- validate_sensor_unit raises ServentInvalidConfigurationError on invalid combos.
- validate_sensor_unit passes silently on valid combos.
- SensorUnits namespace provides correct string constants.
- DEVICE_CLASS_UNITS mapping completeness/consistency spot checks.
- create_sensor integration: raises before any HA call on invalid combo.
"""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.app_infra import AppStatus
from domovoy.plugins.servents import ExtraConfig, ServentsPlugin
from domovoy.plugins.servents.exceptions import ServentInvalidConfigurationError
from domovoy.plugins.servents.sensor_units import (
    DEVICE_CLASS_UNITS,
    SensorUnits,
    validate_sensor_unit,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_servents_plugin() -> tuple[ServentsPlugin, MagicMock]:
    """Return a ServentsPlugin with mocked HA dependencies."""
    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()
    wrapper.status = AppStatus.RUNNING

    plugin = ServentsPlugin("servents_v2", wrapper)

    mock_hass = MagicMock()
    mock_hass.services.servents.create_entity = AsyncMock()
    mock_hass.services.servents.update_state = AsyncMock()
    mock_hass.hass_state_store = MagicMock()
    mock_hass.hass_state_store.wait_for_entity = AsyncMock(return_value=True)

    mock_callbacks = MagicMock()
    mock_meta = MagicMock()
    mock_meta.get_app_name.return_value = "test_app"
    mock_meta.get_module_name.return_value = "test_module"
    mock_meta.get_class_name.return_value = "TestClass"

    p = cast("Any", plugin)
    p._ServentsPlugin__hass = mock_hass
    p._ServentsPlugin__callbacks = mock_callbacks
    p._ServentsPlugin__meta = mock_meta
    plugin.post_prepare()

    return plugin, mock_hass


# ---------------------------------------------------------------------------
# validate_sensor_unit — valid combinations (should not raise)
# ---------------------------------------------------------------------------


class TestValidateSensorUnitValid:
    def test_no_device_class_any_unit_allowed(self) -> None:
        """No device_class means no unit constraint."""
        validate_sensor_unit(None, "widgets")
        validate_sensor_unit(None, None)
        validate_sensor_unit(None, "%")

    def test_temperature_celsius(self) -> None:
        validate_sensor_unit("temperature", "°C")

    def test_temperature_fahrenheit(self) -> None:
        validate_sensor_unit("temperature", "°F")

    def test_temperature_kelvin(self) -> None:
        validate_sensor_unit("temperature", "K")

    def test_battery_percentage(self) -> None:
        validate_sensor_unit("battery", "%")

    def test_humidity_percentage(self) -> None:
        validate_sensor_unit("humidity", "%")

    def test_moisture_percentage(self) -> None:
        validate_sensor_unit("moisture", "%")

    def test_energy_kwh(self) -> None:
        validate_sensor_unit("energy", "kWh")

    def test_energy_wh(self) -> None:
        validate_sensor_unit("energy", "Wh")

    def test_energy_mwh(self) -> None:
        validate_sensor_unit("energy", "MWh")

    def test_power_watt(self) -> None:
        validate_sensor_unit("power", "W")

    def test_power_kw(self) -> None:
        validate_sensor_unit("power", "kW")

    def test_pressure_hpa(self) -> None:
        validate_sensor_unit("pressure", "hPa")

    def test_pressure_psi(self) -> None:
        validate_sensor_unit("pressure", "psi")

    def test_illuminance_lux(self) -> None:
        validate_sensor_unit("illuminance", "lx")

    def test_speed_mps(self) -> None:
        validate_sensor_unit("speed", "m/s")

    def test_speed_kmh(self) -> None:
        validate_sensor_unit("speed", "km/h")

    def test_voltage_v(self) -> None:
        validate_sensor_unit("voltage", "V")

    def test_current_a(self) -> None:
        validate_sensor_unit("current", "A")

    def test_current_ma(self) -> None:
        validate_sensor_unit("current", "mA")

    def test_volume_liters(self) -> None:
        validate_sensor_unit("volume", "L")

    def test_volume_cubic_meters(self) -> None:
        validate_sensor_unit("volume", "m³")

    def test_aqi_unitless(self) -> None:
        """AQI must be unit-less (None)."""
        validate_sensor_unit("aqi", None)

    def test_ph_unitless(self) -> None:
        """PH must be unit-less (None)."""
        validate_sensor_unit("ph", None)

    def test_date_unitless(self) -> None:
        validate_sensor_unit("date", None)

    def test_timestamp_unitless(self) -> None:
        validate_sensor_unit("timestamp", None)

    def test_enum_unitless(self) -> None:
        validate_sensor_unit("enum", None)

    def test_power_factor_none_unitless(self) -> None:
        """power_factor allows both % and None."""
        validate_sensor_unit("power_factor", None)
        validate_sensor_unit("power_factor", "%")

    def test_monetary_any_currency(self) -> None:
        """Monetary accepts any ISO 4217 code — validated by warning only."""
        validate_sensor_unit("monetary", "USD")
        validate_sensor_unit("monetary", "EUR")
        validate_sensor_unit("monetary", "JPY")

    def test_signal_strength_db(self) -> None:
        validate_sensor_unit("signal_strength", "dB")

    def test_signal_strength_dbm(self) -> None:
        validate_sensor_unit("signal_strength", "dBm")

    def test_carbon_dioxide_ppm(self) -> None:
        validate_sensor_unit("carbon_dioxide", "ppm")

    def test_nitrogen_dioxide_ug_m3(self) -> None:
        validate_sensor_unit("nitrogen_dioxide", "μg/m³")

    def test_wind_direction_degrees(self) -> None:
        validate_sensor_unit("wind_direction", "°")

    def test_wind_speed_mps(self) -> None:
        validate_sensor_unit("wind_speed", "m/s")

    def test_weight_kg(self) -> None:
        validate_sensor_unit("weight", "kg")

    def test_weight_lb(self) -> None:
        validate_sensor_unit("weight", "lb")

    def test_gas_cubic_meters(self) -> None:
        validate_sensor_unit("gas", "m³")

    def test_water_liters(self) -> None:
        validate_sensor_unit("water", "L")

    def test_unknown_device_class_no_error(self) -> None:
        """An unknown device class falls through without error."""
        validate_sensor_unit("some_future_class", "furlongs/fortnight")

    def test_servent_id_context_does_not_affect_valid(self) -> None:
        """servent_id is context-only; valid combos still pass."""
        validate_sensor_unit("temperature", "°C", servent_id="app-indoor_temp")


# ---------------------------------------------------------------------------
# validate_sensor_unit — invalid combinations (should raise)
# ---------------------------------------------------------------------------


class TestValidateSensorUnitInvalid:
    def test_temperature_wrong_unit_f_without_degree(self) -> None:
        """'F' is the wrong format for Fahrenheit (should be '°F')."""
        with pytest.raises(ServentInvalidConfigurationError, match="temperature"):
            validate_sensor_unit("temperature", "F")

    def test_temperature_wrong_unit_c_without_degree(self) -> None:
        """'C' is the wrong format for Celsius."""
        with pytest.raises(ServentInvalidConfigurationError, match="temperature"):
            validate_sensor_unit("temperature", "C")

    def test_battery_wrong_unit(self) -> None:
        with pytest.raises(ServentInvalidConfigurationError, match="battery"):
            validate_sensor_unit("battery", "V")

    def test_energy_wrong_unit(self) -> None:
        with pytest.raises(ServentInvalidConfigurationError, match="energy"):
            validate_sensor_unit("energy", "BTU")

    def test_power_wrong_unit(self) -> None:
        with pytest.raises(ServentInvalidConfigurationError, match="power"):
            validate_sensor_unit("power", "kWh")

    def test_illuminance_wrong_unit(self) -> None:
        with pytest.raises(ServentInvalidConfigurationError, match="illuminance"):
            validate_sensor_unit("illuminance", "%")

    def test_humidity_wrong_unit(self) -> None:
        with pytest.raises(ServentInvalidConfigurationError, match="humidity"):
            validate_sensor_unit("humidity", "g/m³")

    def test_aqi_with_unit(self) -> None:
        """AQI must be unit-less."""
        with pytest.raises(ServentInvalidConfigurationError, match="aqi"):
            validate_sensor_unit("aqi", "%")

    def test_date_with_unit(self) -> None:
        with pytest.raises(ServentInvalidConfigurationError, match="date"):
            validate_sensor_unit("date", "days")

    def test_timestamp_with_unit(self) -> None:
        with pytest.raises(ServentInvalidConfigurationError, match="timestamp"):
            validate_sensor_unit("timestamp", "ISO8601")

    def test_error_message_lists_allowed_units(self) -> None:
        """Error message should include the allowed units list."""
        with pytest.raises(ServentInvalidConfigurationError) as exc_info:
            validate_sensor_unit("temperature", "F")
        msg = str(exc_info.value)
        # Should mention allowed units
        assert "°C" in msg or "°F" in msg or "K" in msg

    def test_error_message_includes_servent_id(self) -> None:
        """Error message includes the servent_id when provided."""
        with pytest.raises(ServentInvalidConfigurationError) as exc_info:
            validate_sensor_unit("temperature", "F", servent_id="my_app-outdoor_temp")
        assert "my_app-outdoor_temp" in str(exc_info.value)

    def test_error_message_includes_device_class(self) -> None:
        """Error message includes the device class."""
        with pytest.raises(ServentInvalidConfigurationError) as exc_info:
            validate_sensor_unit("temperature", "F")
        assert "temperature" in str(exc_info.value)

    def test_error_message_includes_bad_unit(self) -> None:
        """Error message includes the bad unit."""
        with pytest.raises(ServentInvalidConfigurationError) as exc_info:
            validate_sensor_unit("temperature", "F")
        assert "F" in str(exc_info.value)

    def test_voltage_wrong_unit(self) -> None:
        with pytest.raises(ServentInvalidConfigurationError, match="voltage"):
            validate_sensor_unit("voltage", "A")

    def test_speed_wrong_unit(self) -> None:
        with pytest.raises(ServentInvalidConfigurationError, match="speed"):
            validate_sensor_unit("speed", "°C")

    def test_carbon_monoxide_wrong_unit(self) -> None:
        with pytest.raises(ServentInvalidConfigurationError, match="carbon_monoxide"):
            validate_sensor_unit("carbon_monoxide", "%")

    def test_wind_direction_wrong_unit(self) -> None:
        with pytest.raises(ServentInvalidConfigurationError, match="wind_direction"):
            validate_sensor_unit("wind_direction", "rad")


# ---------------------------------------------------------------------------
# SensorUnits namespace
# ---------------------------------------------------------------------------


class TestSensorUnits:
    def test_temperature_celsius(self) -> None:
        assert SensorUnits.temperature.celsius == "°C"

    def test_temperature_fahrenheit(self) -> None:
        assert SensorUnits.temperature.fahrenheit == "°F"

    def test_temperature_kelvin(self) -> None:
        assert SensorUnits.temperature.kelvin == "K"

    def test_energy_kwh(self) -> None:
        assert SensorUnits.energy.kilowatt_hours == "kWh"

    def test_energy_wh(self) -> None:
        assert SensorUnits.energy.watt_hours == "Wh"

    def test_power_watts(self) -> None:
        assert SensorUnits.power.watts == "W"

    def test_power_kilowatts(self) -> None:
        assert SensorUnits.power.kilowatts == "kW"

    def test_pressure_hpa(self) -> None:
        assert SensorUnits.pressure.hectopascals == "hPa"

    def test_pressure_psi(self) -> None:
        assert SensorUnits.pressure.psi == "psi"

    def test_speed_mps(self) -> None:
        assert SensorUnits.speed.meters_per_second == "m/s"

    def test_speed_kmh(self) -> None:
        assert SensorUnits.speed.kilometers_per_hour == "km/h"

    def test_voltage_v(self) -> None:
        assert SensorUnits.voltage.volts == "V"

    def test_current_a(self) -> None:
        assert SensorUnits.current.amperes == "A"

    def test_current_ma(self) -> None:
        assert SensorUnits.current.milliamperes == "mA"

    def test_length_meters(self) -> None:
        assert SensorUnits.length.meters == "m"

    def test_length_km(self) -> None:
        assert SensorUnits.length.kilometers == "km"

    def test_mass_kg(self) -> None:
        assert SensorUnits.mass.kilograms == "kg"

    def test_mass_lb(self) -> None:
        assert SensorUnits.mass.pounds == "lb"

    def test_volume_liters(self) -> None:
        assert SensorUnits.volume.liters == "L"

    def test_volume_cubic_meters(self) -> None:
        assert SensorUnits.volume.cubic_meters == "m³"

    def test_frequency_hz(self) -> None:
        assert SensorUnits.frequency.hertz == "Hz"

    def test_lux_constant(self) -> None:
        assert SensorUnits.lux == "lx"

    def test_percentage_constant(self) -> None:
        assert SensorUnits.percentage == "%"

    def test_degrees_constant(self) -> None:
        assert SensorUnits.degrees == "°"

    def test_ppm_constant(self) -> None:
        assert SensorUnits.ppm == "ppm"

    def test_ppb_constant(self) -> None:
        assert SensorUnits.ppb == "ppb"

    def test_ug_m3_constant(self) -> None:
        assert SensorUnits.ug_m3 == "μg/m³"

    def test_db_constant(self) -> None:
        assert SensorUnits.db == "dB"

    def test_dbm_constant(self) -> None:
        assert SensorUnits.dbm == "dBm"

    def test_data_rate_kbps(self) -> None:
        assert SensorUnits.data_rate.kilobits_per_second == "kbit/s"

    def test_data_size_gb(self) -> None:
        assert SensorUnits.data_size.gigabytes == "GB"

    def test_sound_pressure_db(self) -> None:
        assert SensorUnits.sound_pressure.decibels == "dB"

    def test_irradiance_w_m2(self) -> None:
        assert SensorUnits.irradiance.watts_per_square_meter == "W/m²"

    def test_area_m2(self) -> None:
        assert SensorUnits.area.square_meters == "m²"

    def test_precipitation_mm(self) -> None:
        assert SensorUnits.precipitation.millimeters == "mm"

    def test_blood_glucose_mg_dl(self) -> None:
        assert SensorUnits.blood_glucose.milligrams_per_deciliter == "mg/dL"

    def test_sensor_units_values_valid_for_own_device_class(self) -> None:
        """Every SensorUnits.temperature.* value should pass temperature validation."""
        t = SensorUnits.temperature
        for attr in ("celsius", "fahrenheit", "kelvin"):
            unit = getattr(t, attr)
            validate_sensor_unit("temperature", unit)  # must not raise


# ---------------------------------------------------------------------------
# DEVICE_CLASS_UNITS mapping spot checks
# ---------------------------------------------------------------------------


class TestDeviceClassUnitsMapping:
    def test_temperature_has_three_units(self) -> None:
        assert DEVICE_CLASS_UNITS["temperature"] == frozenset({"°C", "°F", "K"})

    def test_battery_only_percentage(self) -> None:
        assert DEVICE_CLASS_UNITS["battery"] == frozenset({"%"})

    def test_energy_contains_kwh(self) -> None:
        assert "kWh" in DEVICE_CLASS_UNITS["energy"]

    def test_power_factor_allows_none(self) -> None:
        assert None in DEVICE_CLASS_UNITS["power_factor"]

    def test_aqi_only_none(self) -> None:
        assert DEVICE_CLASS_UNITS["aqi"] == frozenset({None})

    def test_date_only_none(self) -> None:
        assert DEVICE_CLASS_UNITS["date"] == frozenset({None})

    def test_timestamp_only_none(self) -> None:
        assert DEVICE_CLASS_UNITS["timestamp"] == frozenset({None})

    def test_enum_only_none(self) -> None:
        assert DEVICE_CLASS_UNITS["enum"] == frozenset({None})

    def test_monetary_not_in_mapping(self) -> None:
        """Monetary is handled separately (open ISO 4217 set)."""
        assert "monetary" not in DEVICE_CLASS_UNITS

    def test_all_values_are_frozensets(self) -> None:
        for dc, units in DEVICE_CLASS_UNITS.items():
            assert isinstance(units, frozenset), f"{dc} units should be frozenset"

    def test_wind_direction_degree_sign(self) -> None:
        """Wind direction uses degree sign (°), not (d)."""
        assert "°" in DEVICE_CLASS_UNITS["wind_direction"]

    def test_illuminance_lux(self) -> None:
        assert "lx" in DEVICE_CLASS_UNITS["illuminance"]

    def test_signal_strength_db_and_dbm(self) -> None:
        assert "dB" in DEVICE_CLASS_UNITS["signal_strength"]
        assert "dBm" in DEVICE_CLASS_UNITS["signal_strength"]

    def test_gas_contains_cubic_meters(self) -> None:
        assert "m³" in DEVICE_CLASS_UNITS["gas"]

    def test_water_contains_liters(self) -> None:
        assert "L" in DEVICE_CLASS_UNITS["water"]

    def test_weight_contains_kg_and_lb(self) -> None:
        assert "kg" in DEVICE_CLASS_UNITS["weight"]
        assert "lb" in DEVICE_CLASS_UNITS["weight"]


# ---------------------------------------------------------------------------
# create_sensor integration: validation fires before HA call
# ---------------------------------------------------------------------------


def _no_wait() -> ExtraConfig:
    """ExtraConfig with wait_for_creation=False to skip the HA entity-ready poll."""
    return ExtraConfig(wait_for_creation=False)


@pytest.mark.asyncio
class TestCreateSensorValidation:
    async def test_valid_combo_does_not_raise(self) -> None:
        """Valid device_class + unit should call through to HA without error."""
        plugin, mock_hass = _make_servents_plugin()
        await plugin.create_sensor(
            "temp_sensor",
            "Temperature",
            device_class="temperature",
            unit_of_measurement="°C",
            state_class="measurement",
            creation_config=_no_wait(),
        )
        mock_hass.services.servents.create_entity.assert_awaited()

    async def test_invalid_unit_raises_before_ha_call(self) -> None:
        """Invalid unit must raise ServentInvalidConfigurationError before any HA call."""
        plugin, mock_hass = _make_servents_plugin()
        with pytest.raises(ServentInvalidConfigurationError):
            await plugin.create_sensor(
                "temp_sensor",
                "Temperature",
                device_class="temperature",
                unit_of_measurement="F",  # wrong — should be "°F"
                creation_config=_no_wait(),
            )
        mock_hass.services.servents.create_entity.assert_not_awaited()

    async def test_invalid_unit_error_mentions_device_class(self) -> None:
        """Error message must mention the device class."""
        plugin, _ = _make_servents_plugin()
        with pytest.raises(ServentInvalidConfigurationError) as exc_info:
            await plugin.create_sensor(
                "batt",
                "Battery",
                device_class="battery",
                unit_of_measurement="V",
                creation_config=_no_wait(),
            )
        assert "battery" in str(exc_info.value)

    async def test_no_device_class_any_unit_passes(self) -> None:
        """Sensors without a device_class accept any unit (or None)."""
        plugin, mock_hass = _make_servents_plugin()
        await plugin.create_sensor(
            "custom_sensor",
            "Custom",
            unit_of_measurement="widgets",
            creation_config=_no_wait(),
        )
        mock_hass.services.servents.create_entity.assert_awaited()

    async def test_no_unit_no_device_class_passes(self) -> None:
        """Sensors without device_class or unit are always valid."""
        plugin, mock_hass = _make_servents_plugin()
        await plugin.create_sensor("plain", "Plain Sensor", creation_config=_no_wait())
        mock_hass.services.servents.create_entity.assert_awaited()

    async def test_sensor_units_constant_is_valid(self) -> None:
        """Using SensorUnits.temperature.celsius should always be accepted."""
        plugin, mock_hass = _make_servents_plugin()
        await plugin.create_sensor(
            "temp",
            "Temperature",
            device_class="temperature",
            unit_of_measurement=SensorUnits.temperature.celsius,
            creation_config=_no_wait(),
        )
        mock_hass.services.servents.create_entity.assert_awaited()

    async def test_power_invalid_unit_raises(self) -> None:
        plugin, mock_hass = _make_servents_plugin()
        with pytest.raises(ServentInvalidConfigurationError):
            await plugin.create_sensor(
                "power_sensor",
                "Power",
                device_class="power",
                unit_of_measurement="kWh",  # wrong — kWh is energy, not power
                creation_config=_no_wait(),
            )
        mock_hass.services.servents.create_entity.assert_not_awaited()

    async def test_monetary_any_currency_passes(self) -> None:
        """Monetary device class should accept any currency string."""
        plugin, mock_hass = _make_servents_plugin()
        await plugin.create_sensor(
            "price",
            "Price",
            device_class="monetary",
            unit_of_measurement="USD",
            creation_config=_no_wait(),
        )
        mock_hass.services.servents.create_entity.assert_awaited()
