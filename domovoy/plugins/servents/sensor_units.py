"""Unit/device-class validation and ergonomic unit constants for ServEnt sensors.

hand-curated mapping of HA sensor device-class -> valid units,
derived from Home Assistant's ``DEVICE_CLASS_UNITS`` and
``DEVICE_CLASS_STATE_CLASSES`` in ``homeassistant/components/sensor/const.py``.

App authors can import :data:`SensorUnits` for tab-completion-friendly unit
strings::

    from domovoy.plugins.servents.sensor_units import SensorUnits

    await self.servents.create_sensor(
        "indoor_temp", "Indoor Temperature",
        device_class="temperature",
        unit_of_measurement=SensorUnits.temperature.celsius,
        state_class="measurement",
    )

The :func:`validate_sensor_unit` function is called automatically by
:meth:`ServentsPlugin.create_sensor` and raises
:class:`~domovoy.plugins.servents.exceptions.ServentInvalidConfigurationError`
before any HA service call is made.
"""

from __future__ import annotations

from typing import Final

# ---------------------------------------------------------------------------
# Unit string constants — one namespace object per device class.
# Values match the HA StrEnum / Final values from homeassistant.const.
# ---------------------------------------------------------------------------


class _TemperatureUnits:
    celsius: Final = "°C"
    fahrenheit: Final = "°F"
    kelvin: Final = "K"


class _TimeUnits:
    microseconds: Final = "μs"
    milliseconds: Final = "ms"
    seconds: Final = "s"
    minutes: Final = "min"
    hours: Final = "h"
    days: Final = "d"
    weeks: Final = "w"
    months: Final = "m"
    years: Final = "y"


class _LengthUnits:
    millimeters: Final = "mm"
    centimeters: Final = "cm"
    meters: Final = "m"
    kilometers: Final = "km"
    inches: Final = "in"
    feet: Final = "ft"
    yards: Final = "yd"
    miles: Final = "mi"
    nautical_miles: Final = "nmi"


class _MassUnits:
    grams: Final = "g"
    kilograms: Final = "kg"
    milligrams: Final = "mg"
    micrograms: Final = "μg"
    ounces: Final = "oz"
    pounds: Final = "lb"
    stones: Final = "st"


class _EnergyUnits:
    joules: Final = "J"
    kilojoules: Final = "kJ"
    megajoules: Final = "MJ"
    gigajoules: Final = "GJ"
    milliwatt_hours: Final = "mWh"
    watt_hours: Final = "Wh"
    kilowatt_hours: Final = "kWh"
    megawatt_hours: Final = "MWh"
    gigawatt_hours: Final = "GWh"
    terawatt_hours: Final = "TWh"
    calories: Final = "cal"
    kilocalories: Final = "kcal"
    megacalories: Final = "Mcal"
    gigacalories: Final = "Gcal"


class _PowerUnits:
    milliwatts: Final = "mW"
    watts: Final = "W"
    kilowatts: Final = "kW"
    megawatts: Final = "MW"
    gigawatts: Final = "GW"
    terawatts: Final = "TW"
    btu_per_hour: Final = "BTU/h"


class _PressureUnits:
    millipascals: Final = "mPa"
    pascals: Final = "Pa"
    hectopascals: Final = "hPa"
    kilopascals: Final = "kPa"
    bar: Final = "bar"
    centibar: Final = "cbar"
    millibar: Final = "mbar"
    mmhg: Final = "mmHg"
    inhg: Final = "inHg"
    inh2o: Final = "inH₂O"
    psi: Final = "psi"


class _VolumeUnits:
    cubic_feet: Final = "ft³"
    ccf: Final = "CCF"
    mcf: Final = "MCF"
    cubic_meters: Final = "m³"
    liters: Final = "L"
    milliliters: Final = "mL"
    gallons: Final = "gal"
    fluid_ounces: Final = "fl. oz."


class _VolumeFlowRateUnits:
    cubic_meters_per_hour: Final = "m³/h"
    cubic_meters_per_minute: Final = "m³/min"
    cubic_meters_per_second: Final = "m³/s"
    cubic_feet_per_minute: Final = "ft³/min"
    liters_per_hour: Final = "L/h"
    liters_per_minute: Final = "L/min"
    liters_per_second: Final = "L/s"
    gallons_per_hour: Final = "gal/h"
    gallons_per_minute: Final = "gal/min"
    milliliters_per_second: Final = "mL/s"


class _SpeedUnits:
    beaufort: Final = "Beaufort"
    feet_per_second: Final = "ft/s"
    inches_per_second: Final = "in/s"
    meters_per_minute: Final = "m/min"
    meters_per_second: Final = "m/s"
    kilometers_per_hour: Final = "km/h"
    knots: Final = "kn"
    miles_per_hour: Final = "mph"
    millimeters_per_second: Final = "mm/s"


class _VolumetricFluxUnits:
    """Precipitation intensity / volumetric flux units."""

    inches_per_day: Final = "in/d"
    inches_per_hour: Final = "in/h"
    millimeters_per_day: Final = "mm/d"
    millimeters_per_hour: Final = "mm/h"


class _FrequencyUnits:
    hertz: Final = "Hz"
    kilohertz: Final = "kHz"
    megahertz: Final = "MHz"
    gigahertz: Final = "GHz"


class _ElectricCurrentUnits:
    milliamperes: Final = "mA"
    amperes: Final = "A"


class _ElectricPotentialUnits:
    microvolts: Final = "μV"
    millivolts: Final = "mV"
    volts: Final = "V"
    kilovolts: Final = "kV"
    megavolts: Final = "MV"


class _DataRateUnits:
    bits_per_second: Final = "bit/s"
    kilobits_per_second: Final = "kbit/s"
    megabits_per_second: Final = "Mbit/s"
    gigabits_per_second: Final = "Gbit/s"
    bytes_per_second: Final = "B/s"
    kilobytes_per_second: Final = "kB/s"
    megabytes_per_second: Final = "MB/s"
    gigabytes_per_second: Final = "GB/s"
    kibibytes_per_second: Final = "KiB/s"
    mebibytes_per_second: Final = "MiB/s"
    gibibytes_per_second: Final = "GiB/s"


class _InformationUnits:
    bits: Final = "bit"
    kilobits: Final = "kbit"
    megabits: Final = "Mbit"
    gigabits: Final = "Gbit"
    bytes: Final = "B"
    kilobytes: Final = "kB"
    megabytes: Final = "MB"
    gigabytes: Final = "GB"
    terabytes: Final = "TB"
    petabytes: Final = "PB"
    exabytes: Final = "EB"
    zettabytes: Final = "ZB"
    yottabytes: Final = "YB"
    kibibytes: Final = "KiB"
    mebibytes: Final = "MiB"
    gibibytes: Final = "GiB"
    tebibytes: Final = "TiB"
    pebibytes: Final = "PiB"
    exbibytes: Final = "EiB"
    zebibytes: Final = "ZiB"
    yobibytes: Final = "YiB"


class _AreaUnits:
    square_meters: Final = "m²"
    square_centimeters: Final = "cm²"
    square_kilometers: Final = "km²"
    square_millimeters: Final = "mm²"
    square_inches: Final = "in²"
    square_feet: Final = "ft²"
    square_yards: Final = "yd²"
    square_miles: Final = "mi²"
    acres: Final = "ac"
    hectares: Final = "ha"


class _IrradianceUnits:
    watts_per_square_meter: Final = "W/m²"
    btu_per_hour_square_foot: Final = "BTU/(h⋅ft²)"


class _SoundPressureUnits:
    decibels: Final = "dB"
    decibels_a_weighted: Final = "dBA"


class _ApparentPowerUnits:
    millivolt_amperes: Final = "mVA"
    volt_amperes: Final = "VA"
    kilovolt_amperes: Final = "kVA"


class _ReactivePowerUnits:
    millivar: Final = "mvar"
    var: Final = "var"
    kilovar: Final = "kvar"


class _ReactiveEnergyUnits:
    varh: Final = "varh"
    kilovarh: Final = "kvarh"


class _EnergyDistanceUnits:
    kwh_per_100km: Final = "kWh/100km"
    wh_per_km: Final = "Wh/km"
    miles_per_kwh: Final = "mi/kWh"
    km_per_kwh: Final = "km/kWh"


class _ConductivityUnits:
    siemens_per_cm: Final = "S/cm"
    microsiemens_per_cm: Final = "μS/cm"
    millisiemens_per_cm: Final = "mS/cm"


class _BloodGlucoseUnits:
    milligrams_per_deciliter: Final = "mg/dL"
    millimoles_per_liter: Final = "mmol/L"


class _PrecipitationUnits:
    inches: Final = "in"
    millimeters: Final = "mm"
    centimeters: Final = "cm"


class _SensorUnits:
    """Ergonomic namespace for common sensor unit strings.

    Use ``SensorUnits.<device_class>.<unit_name>`` for tab-completion-friendly
    unit literals when calling :meth:`~domovoy.plugins.servents.ServentsPlugin.create_sensor`.

    Example::

        from domovoy.plugins.servents.sensor_units import SensorUnits

        sensor = await self.servents.create_sensor(
            "indoor_temp", "Indoor Temperature",
            device_class="temperature",
            unit_of_measurement=SensorUnits.temperature.celsius,
            state_class="measurement",
        )
    """

    temperature = _TemperatureUnits()
    """Temperature: ``°C``, ``°F``, ``K``."""

    time = _TimeUnits()
    """Duration (for ``duration`` device class): ``s``, ``min``, ``h``, ``d``, …"""

    length = _LengthUnits()
    """Distance: ``mm``, ``cm``, ``m``, ``km``, ``in``, ``ft``, …"""

    mass = _MassUnits()
    """Weight/mass: ``g``, ``kg``, ``mg``, ``μg``, ``oz``, ``lb``, …"""

    energy = _EnergyUnits()
    """Energy: ``Wh``, ``kWh``, ``J``, …"""

    power = _PowerUnits()
    """Power: ``W``, ``kW``, ``mW``, …"""

    pressure = _PressureUnits()
    """Pressure: ``hPa``, ``Pa``, ``psi``, ``mbar``, …"""

    volume = _VolumeUnits()
    """Volume: ``L``, ``mL``, ``m³``, ``gal``, …"""

    volume_flow_rate = _VolumeFlowRateUnits()
    """Volume flow rate: ``m³/h``, ``L/min``, …"""

    speed = _SpeedUnits()
    """Speed: ``m/s``, ``km/h``, ``mph``, ``kn``, …"""

    precipitation_intensity = _VolumetricFluxUnits()
    """Precipitation intensity: ``mm/h``, ``in/h``, …"""

    frequency = _FrequencyUnits()
    """Frequency: ``Hz``, ``kHz``, ``MHz``, ``GHz``."""

    current = _ElectricCurrentUnits()
    """Electric current: ``A``, ``mA``."""

    voltage = _ElectricPotentialUnits()
    """Voltage: ``V``, ``mV``, ``kV``, …"""

    data_rate = _DataRateUnits()
    """Data rate: ``bit/s``, ``kbit/s``, ``MB/s``, …"""

    data_size = _InformationUnits()
    """Data size: ``B``, ``kB``, ``MB``, ``GiB``, …"""

    area = _AreaUnits()
    """Area: ``m²``, ``ft²``, ``ha``, …"""

    irradiance = _IrradianceUnits()
    """Irradiance: ``W/m²``, ``BTU/(h⋅ft²)``."""

    sound_pressure = _SoundPressureUnits()
    """Sound pressure: ``dB``, ``dBA``."""

    apparent_power = _ApparentPowerUnits()
    """Apparent power: ``VA``, ``kVA``, ``mVA``."""

    reactive_power = _ReactivePowerUnits()
    """Reactive power: ``var``, ``kvar``, ``mvar``."""

    reactive_energy = _ReactiveEnergyUnits()
    """Reactive energy: ``varh``, ``kvarh``."""

    energy_distance = _EnergyDistanceUnits()
    """Energy distance: ``kWh/100km``, ``Wh/km``, …"""

    conductivity = _ConductivityUnits()
    """Conductivity: ``S/cm``, ``μS/cm``, ``mS/cm``."""

    blood_glucose = _BloodGlucoseUnits()
    """Blood glucose concentration: ``mg/dL``, ``mmol/L``."""

    precipitation = _PrecipitationUnits()
    """Accumulated precipitation: ``mm``, ``cm``, ``in``."""

    percentage: Final = "%"
    """Percentage (``%``), used for battery, humidity, moisture, power_factor."""

    lux: Final = "lx"
    """Illuminance in lux (``lx``)."""

    degrees: Final = "°"
    """Wind direction in degrees (``°``)."""

    ppm: Final = "ppm"
    """Parts per million (``ppm``)."""

    ppb: Final = "ppb"
    """Parts per billion (``ppb``)."""

    ug_m3: Final = "μg/m³"
    """Micrograms per cubic metre (``μg/m³``)."""

    mg_m3: Final = "mg/m³"
    """Milligrams per cubic metre (``mg/m³``)."""

    g_m3: Final = "g/m³"
    """Grams per cubic metre (``g/m³``)."""

    db: Final = "dB"
    """Decibels (``dB``), used for signal strength and sound pressure."""

    dbm: Final = "dBm"
    """Decibels-milliwatt (``dBm``), used for signal strength."""


#: Singleton namespace object — import and use as ``SensorUnits.temperature.celsius``.
SensorUnits = _SensorUnits()


# ---------------------------------------------------------------------------
# Validation mapping: device_class -> frozenset of accepted unit strings.
# Derived from HA's DEVICE_CLASS_UNITS in sensor/const.py.
# None in the set means "unit-less is valid".
# ---------------------------------------------------------------------------

#: Mapping from ``SensorDeviceClass`` string value to the frozenset of accepted
#: ``unit_of_measurement`` strings (or ``None`` for unit-less).
#:
#: Device classes that accept *any* unit (``monetary``) or have no unit
#: constraint (``aqi``, ``ph``, ``power_factor`` partial) are handled
#: explicitly; ``date``, ``timestamp``, and ``enum`` must be unit-less.
DEVICE_CLASS_UNITS: Final[dict[str, frozenset[str | None]]] = {
    "absolute_humidity": frozenset({"g/m³", "mg/m³"}),
    "apparent_power": frozenset({"mVA", "VA", "kVA"}),
    "aqi": frozenset({None}),
    "area": frozenset({"m²", "cm²", "km²", "mm²", "in²", "ft²", "yd²", "mi²", "ac", "ha"}),
    "atmospheric_pressure": frozenset({
        "mPa", "Pa", "hPa", "kPa", "bar", "cbar", "mbar", "mmHg", "inHg", "inH₂O", "psi",
    }),
    "battery": frozenset({"%"}),
    "blood_glucose_concentration": frozenset({"mg/dL", "mmol/L"}),
    "carbon_monoxide": frozenset({"ppm", "mg/m³", "μg/m³"}),
    "carbon_dioxide": frozenset({"ppm"}),
    "conductivity": frozenset({"S/cm", "μS/cm", "mS/cm"}),
    "current": frozenset({"mA", "A"}),
    "data_rate": frozenset({
        "bit/s", "kbit/s", "Mbit/s", "Gbit/s",
        "B/s", "kB/s", "MB/s", "GB/s",
        "KiB/s", "MiB/s", "GiB/s",
    }),
    "data_size": frozenset({
        "bit", "kbit", "Mbit", "Gbit",
        "B", "kB", "MB", "GB", "TB", "PB", "EB", "ZB", "YB",
        "KiB", "MiB", "GiB", "TiB", "PiB", "EiB", "ZiB", "YiB",
    }),
    "date": frozenset({None}),
    "distance": frozenset({"mm", "cm", "m", "km", "in", "ft", "yd", "mi", "nmi"}),
    "duration": frozenset({"μs", "ms", "s", "min", "h", "d"}),
    "energy": frozenset({
        "J", "kJ", "MJ", "GJ",
        "mWh", "Wh", "kWh", "MWh", "GWh", "TWh",
        "cal", "kcal", "Mcal", "Gcal",
    }),
    "energy_distance": frozenset({"kWh/100km", "Wh/km", "mi/kWh", "km/kWh"}),
    "energy_storage": frozenset({
        "J", "kJ", "MJ", "GJ",
        "mWh", "Wh", "kWh", "MWh", "GWh", "TWh",
        "cal", "kcal", "Mcal", "Gcal",
    }),
    "enum": frozenset({None}),
    "frequency": frozenset({"Hz", "kHz", "MHz", "GHz"}),
    "gas": frozenset({"ft³", "CCF", "MCF", "m³", "L"}),
    "humidity": frozenset({"%"}),
    "illuminance": frozenset({"lx"}),
    "irradiance": frozenset({"W/m²", "BTU/(h⋅ft²)"}),
    "moisture": frozenset({"%"}),
    # monetary: ISO4217 currency codes — any 3-letter string; validated by warning only
    "nitrogen_dioxide": frozenset({"μg/m³"}),
    "nitrogen_monoxide": frozenset({"μg/m³"}),
    "nitrous_oxide": frozenset({"μg/m³"}),
    "ozone": frozenset({"μg/m³"}),
    "ph": frozenset({None}),
    "pm1": frozenset({"μg/m³"}),
    "pm10": frozenset({"μg/m³"}),
    "pm25": frozenset({"μg/m³"}),
    "pm4": frozenset({"μg/m³"}),
    "power_factor": frozenset({"%", None}),
    "power": frozenset({"mW", "W", "kW", "MW", "GW", "TW", "BTU/h"}),
    "precipitation": frozenset({"in", "mm", "cm"}),
    "precipitation_intensity": frozenset({"in/d", "in/h", "mm/d", "mm/h"}),
    "pressure": frozenset({
        "mPa", "Pa", "hPa", "kPa", "bar", "cbar", "mbar", "mmHg", "inHg", "inH₂O", "psi",
    }),
    "reactive_energy": frozenset({"varh", "kvarh"}),
    "reactive_power": frozenset({"mvar", "var", "kvar"}),
    "signal_strength": frozenset({"dB", "dBm"}),
    "sound_pressure": frozenset({"dB", "dBA"}),
    "speed": frozenset({
        "Beaufort", "ft/s", "in/s", "m/min", "m/s", "km/h", "kn", "mph", "mm/s",
        "in/d", "in/h", "mm/d", "mm/h",
    }),
    "sulphur_dioxide": frozenset({"μg/m³"}),
    "temperature": frozenset({"°C", "°F", "K"}),
    "temperature_delta": frozenset({"°C", "°F", "K"}),
    "timestamp": frozenset({None}),
    "volatile_organic_compounds": frozenset({"μg/m³", "mg/m³"}),
    "volatile_organic_compounds_parts": frozenset({"ppb", "ppm"}),
    "voltage": frozenset({"μV", "mV", "V", "kV", "MV"}),
    "volume": frozenset({"ft³", "CCF", "MCF", "m³", "L", "mL", "gal", "fl. oz."}),
    "volume_flow_rate": frozenset({
        "m³/h", "m³/min", "m³/s",
        "ft³/min",
        "L/h", "L/min", "L/s",
        "gal/h", "gal/min",
        "mL/s",
    }),
    "volume_storage": frozenset({"ft³", "CCF", "MCF", "m³", "L", "mL", "gal", "fl. oz."}),
    "water": frozenset({"ft³", "CCF", "MCF", "m³", "L", "gal"}),
    "weight": frozenset({"g", "kg", "mg", "μg", "oz", "lb", "st"}),
    "wind_direction": frozenset({"°"}),
    "wind_speed": frozenset({
        "Beaufort", "ft/s", "in/s", "m/min", "m/s", "km/h", "kn", "mph", "mm/s",
    }),
}

# Device classes that allow any ISO 4217 currency code as unit — validated by
# warning only, not by strict allowlist.
_MONETARY_DEVICE_CLASSES: Final = frozenset({"monetary"})

# Device classes that must have no unit (None only).
_UNITLESS_DEVICE_CLASSES: Final = frozenset({"aqi", "ph", "date", "timestamp", "enum"})

# Device classes where None is ALSO a valid unit (power_factor).
_ALLOWS_NONE_UNIT: Final = frozenset(dc for dc, units in DEVICE_CLASS_UNITS.items() if None in units)


def validate_sensor_unit(
    device_class: str | None,
    unit_of_measurement: str | None,
    *,
    servent_id: str = "",
) -> None:
    """Validate that *unit_of_measurement* is accepted for *device_class*.

    Raises :class:`~domovoy.plugins.servents.exceptions.ServentInvalidConfigurationError`
    with a human-readable message listing the allowed units when the combination
    is invalid.

    Does nothing when *device_class* is ``None`` (no constraint applies) or when
    the device class is ``"monetary"`` (any ISO 4217 currency code is allowed).

    Args:
        device_class: The sensor device class string (e.g. ``"temperature"``).
        unit_of_measurement: The unit string (e.g. ``"°C"``), or ``None`` for
            unit-less sensors.
        servent_id: Optional servent id for error context.

    """
    if device_class is None:
        # No device class — no unit constraint.
        return

    if device_class in _MONETARY_DEVICE_CLASSES:
        # Any ISO 4217 currency code is valid; we do not maintain the full list.
        return

    allowed = DEVICE_CLASS_UNITS.get(device_class)
    if allowed is None:
        # Unknown device class — no constraint we can check (HA will validate).
        return

    if unit_of_measurement in allowed:
        return

    # Construct a readable sorted list of allowed units for the error message.
    display_units = sorted(
        (u if u is not None else "(none / unit-less)" for u in allowed),
        key=lambda s: s.lower(),
    )
    ctx = f" for servent '{servent_id}'" if servent_id else ""
    msg = (
        f"Invalid unit_of_measurement {unit_of_measurement!r} for sensor "
        f"device_class={device_class!r}{ctx}. "
        f"Allowed units: {display_units}"
    )
    from domovoy.plugins.servents.exceptions import ServentInvalidConfigurationError  # noqa: PLC0415

    raise ServentInvalidConfigurationError(msg)
