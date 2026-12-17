"""Command/ack protocol types for controllable ServEnt entities.

Controllable entities (light, cover, fan, climate — and lock, valve,
siren) are *command-callback* entities: Home Assistant sends a
desired-state command to the app, and the app confirms the actual state with
``report(...)``. The protocol pieces are:

- **Command event.** The ServEnts component fires a single shared HA event,
  ``servent.entity_command``, whenever HA asks a controllable servent entity
  to do something. The event data envelope is::

      {
          "servent_id": "<app-prefixed servent_id>",
          "entity_type": "light" | "cover" | "fan" | ...,
          "command": { ...partial intent fields... },
      }

- **Partial intent.** Command dataclasses (:class:`LightCommand`,
  :class:`CoverCommand`, :class:`FanCommand`, :class:`ClimateCommand`,
  :class:`LockCommand`, :class:`ValveCommand`, :class:`SirenCommand`) carry
  only the fields HA asked for; every field is optional. Unknown keys in the
  ``command`` dict are ignored, so newer components can talk to older Domovoys.

- **Ack via report().** ``report(...)`` routes through the existing
  ``servents.update_state`` service with a *dict* state payload holding the
  platform's native fields. Fields set to ``None`` are omitted and left
  unchanged by the component, so ``report()`` serves both command acks and
  out-of-band physical-state updates (e.g. an IR remote changed the device).

- **No-ack / optimistic behavior.** By default (``optimistic=False``) the
  component NEVER changes entity state when a command arrives — HA state only
  moves when the app calls ``report()``. If the app does not report within
  ``ack_timeout`` (default 30s) after a command, Domovoy logs a warning and
  the HA UI snaps back to the last reported state. With ``optimistic=True``
  the component applies the commanded state immediately (and still fires the
  command event); ``report()`` may later correct it and no ack warning is
  emitted. Exceptions raised from ``on_command`` are logged by the standard
  callback instrumentation and leave entity state untouched.

NOTE: The entity-config dataclasses and entity-type values defined here are
the Domovoy side of a cross-repository contract. Once ``servents-data-model``
ships them (>= 0.7.0) these definitions migrate there and this module keeps
only the command dataclasses and re-exports.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal, Self

from serde import serde
from servents.data_model.entity_configs import EntityConfig

# The single shared HA event fired by the ServEnts component for every
# controllable-entity command. Listeners filter by ``servent_id``.
SERVENT_ENTITY_COMMAND_EVENT = "servent.entity_command"


class ControllableEntityType(StrEnum):
    """Entity-type wire values for controllable platforms.

    These are destined for ``servents.data_model.entity_types.EntityType``;
    they live here until the data-model package ships them.
    """

    LIGHT = "light"
    COVER = "cover"
    FAN = "fan"
    CLIMATE = "climate"
    LOCK = "lock"
    VALVE = "valve"
    SIREN = "siren"


CoverDeviceClass = Literal[
    "awning",
    "blind",
    "curtain",
    "damper",
    "door",
    "garage",
    "gate",
    "shade",
    "shutter",
    "window",
]


# ---------------------------------------------------------------------------
# Entity configs (cross-repo contract; migrate to servents-data-model >=0.7.0)
# ---------------------------------------------------------------------------


@serde
@dataclass(kw_only=True)
class LightConfig(EntityConfig):
    entity_type: ControllableEntityType = ControllableEntityType.LIGHT  # pyright: ignore[reportIncompatibleVariableOverride]
    supports_brightness: bool = False
    optimistic: bool = False


@serde
@dataclass(kw_only=True)
class CoverConfig(EntityConfig):
    entity_type: ControllableEntityType = ControllableEntityType.COVER  # pyright: ignore[reportIncompatibleVariableOverride]
    device_class: CoverDeviceClass | None = None
    supports_position: bool = False
    supports_stop: bool = False
    optimistic: bool = False


@serde
@dataclass(kw_only=True)
class FanConfig(EntityConfig):
    entity_type: ControllableEntityType = ControllableEntityType.FAN  # pyright: ignore[reportIncompatibleVariableOverride]
    supports_percentage: bool = False
    preset_modes: list[str] | None = None
    optimistic: bool = False


ClimateTemperatureUnit = Literal["C", "F"]

# Every HA hvac mode that maps 1:1 to a servent climate state. The component
# advertises exactly the subset declared in ``ClimateConfig.hvac_modes``.
CLIMATE_HVAC_MODES: frozenset[str] = frozenset(
    {"off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"},
)


@serde
@dataclass(kw_only=True)
class ClimateConfig(EntityConfig):
    """Config for a controllable ``climate`` servent entity.

    Climate is the richest controllable platform: the state (``hvac_mode``) is
    one dimension, and target temperatures / fan / preset / swing modes are
    attributes. The feature flags the component advertises to HA are derived
    from this config, so its fields double as the HA ``supported_features`` /
    supported-mode declarations:

    - ``hvac_modes`` — the modes HA offers on the thermostat card.
    - ``supports_target_temperature`` vs ``supports_target_temperature_range``
      are **mutually exclusive** (HA's ``TARGET_TEMPERATURE`` and
      ``TARGET_TEMPERATURE_RANGE`` features cannot both apply to one entity).
      Validated at construction; see :meth:`__post_init__`.
    - ``fan_modes`` / ``preset_modes`` / ``swing_modes`` — when non-empty,
      advertise the matching HA feature flag and populate the picker lists.
    - ``min_temp`` / ``max_temp`` / ``temp_step`` — thermostat bounds.
    - ``temperature_unit`` — ``"C"`` (default) or ``"F"``.
    """

    entity_type: ControllableEntityType = ControllableEntityType.CLIMATE  # pyright: ignore[reportIncompatibleVariableOverride]
    hvac_modes: list[str] | None = None
    supports_target_temperature: bool = True
    supports_target_temperature_range: bool = False
    min_temp: float | int | None = None
    max_temp: float | int | None = None
    temp_step: float | int | None = None
    fan_modes: list[str] | None = None
    preset_modes: list[str] | None = None
    swing_modes: list[str] | None = None
    temperature_unit: ClimateTemperatureUnit = "C"
    optimistic: bool = False

    def __post_init__(self) -> None:
        # TARGET_TEMPERATURE and TARGET_TEMPERATURE_RANGE are mutually exclusive
        # HA features — an entity is either a single-setpoint thermostat or a
        # heat/cool range thermostat, never both.
        if self.supports_target_temperature and self.supports_target_temperature_range:
            msg = (
                "A climate entity cannot support both a single target temperature and a "
                "target temperature range. Set exactly one of "
                "supports_target_temperature / supports_target_temperature_range."
            )
            raise ValueError(msg)

        if not self.supports_target_temperature and not self.supports_target_temperature_range:
            msg = (
                "A climate entity must support either a single target temperature or a "
                "target temperature range. Set one of "
                "supports_target_temperature / supports_target_temperature_range."
            )
            raise ValueError(msg)

        if self.hvac_modes is not None:
            unknown = [m for m in self.hvac_modes if m not in CLIMATE_HVAC_MODES]
            if unknown:
                msg = f"Unknown hvac_modes {unknown!r}. Valid HA hvac modes are {sorted(CLIMATE_HVAC_MODES)}."
                raise ValueError(msg)
            if "off" not in self.hvac_modes:
                # HA thermostats always allow turning off; keep the list honest.
                self.hvac_modes = ["off", *self.hvac_modes]

        if self.min_temp is not None and self.max_temp is not None and self.min_temp >= self.max_temp:
            msg = f"min_temp ({self.min_temp}) must be strictly less than max_temp ({self.max_temp})."
            raise ValueError(msg)

        # temperature_unit is a Literal["C", "F"]; serde/beartype rejects any
        # other value at construction, so no manual guard is needed here.


# ---------------------------------------------------------------------------
# Command dataclasses (partial intent; every field optional)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ServentCommand:
    """Base class for desired-state commands sent by HA to an app.

    Commands carry *partial* intent: only the fields HA asked to change are
    set; everything else is ``None``. ``from_event_data`` ignores unknown
    keys so the pattern extends to future platforms without protocol
    changes (as it did for climate, lock, valve, and siren).
    """

    @classmethod
    def from_event_data(cls, data: dict[str, Any]) -> Self:
        field_names = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in field_names})

    def is_empty(self) -> bool:
        """Return True when no field carries intent (all fields are None)."""
        return all(getattr(self, f.name) is None for f in dataclasses.fields(self))


@dataclass(frozen=True, kw_only=True)
class LightCommand(ServentCommand):
    state: bool | None = None
    brightness: int | None = None


@dataclass(frozen=True, kw_only=True)
class CoverCommand(ServentCommand):
    action: Literal["open", "close", "stop"] | None = None
    position: int | None = None


@dataclass(frozen=True, kw_only=True)
class FanCommand(ServentCommand):
    state: bool | None = None
    percentage: int | None = None
    preset_mode: str | None = None


@dataclass(frozen=True, kw_only=True)
class ClimateCommand(ServentCommand):
    """Desired-state command for a climate/thermostat entity.

    Partial intent, like every :class:`ServentCommand`: HA sets only the
    dimension it is changing. A ``climate.set_temperature`` service call sets
    ``target_temperature`` (single-setpoint mode) or ``target_temp_low`` /
    ``target_temp_high`` (range mode); ``climate.set_hvac_mode`` sets
    ``hvac_mode``; ``climate.set_fan_mode`` / ``set_preset_mode`` /
    ``set_swing_mode`` set the matching field. Unknown keys are ignored.
    """

    hvac_mode: str | None = None
    target_temperature: float | None = None
    target_temp_high: float | None = None
    target_temp_low: float | None = None
    fan_mode: str | None = None
    preset_mode: str | None = None
    swing_mode: str | None = None


# ---------------------------------------------------------------------------
# Long-tail controllable entity types — lock, valve, siren
# ---------------------------------------------------------------------------

# HA's ValveDeviceClass (homeassistant.components.valve). Locks and sirens
# have no device_class in HA, so only valve gets one here.
ValveDeviceClass = Literal["water", "gas"]


@serde
@dataclass(kw_only=True)
class LockConfig(EntityConfig):
    """Config for a controllable ``lock`` servent entity.

    Presents a lock in Home Assistant; the HA UI renders a lock/unlock button
    and confirms the action. When ``supports_open=True`` the lock also
    advertises the OPEN feature (e.g. a gate with a momentary release).

    When ``code_format`` is set the HA UI prompts the user for a code before
    issuing lock/unlock/open. The raw code string arrives on the command as
    :attr:`LockCommand.code`.
    """

    entity_type: ControllableEntityType = ControllableEntityType.LOCK  # pyright: ignore[reportIncompatibleVariableOverride]
    supports_open: bool = False
    code_format: str | None = None
    optimistic: bool = False


@serde
@dataclass(kw_only=True)
class ValveConfig(EntityConfig):
    """Config for a controllable ``valve`` servent entity.

    Valves share HA's cover semantics (open/close/stop/set_position), but they
    render as a valve on the dashboard and are treated as fluid controllers by
    HomeKit. Feature flags mirror ``CoverConfig``:

    - ``device_class``: ``"water"`` or ``"gas"`` (HA ``ValveDeviceClass``).
    - ``supports_position``: expose the ``set_position`` service (0-100%).
    - ``supports_stop``: expose the ``stop`` service.
    """

    entity_type: ControllableEntityType = ControllableEntityType.VALVE  # pyright: ignore[reportIncompatibleVariableOverride]
    device_class: ValveDeviceClass | None = None
    supports_position: bool = False
    supports_stop: bool = False
    optimistic: bool = False


@serde
@dataclass(kw_only=True)
class SirenConfig(EntityConfig):
    """Config for a controllable ``siren`` servent entity.

    Sirens are binary on/off devices whose ``turn_on`` service optionally
    accepts tone, volume, and duration parameters. Feature flags advertise
    exactly the capabilities you declare:

    - ``available_tones``: non-empty list of named tones (strings) advertises
      the TONES feature; the selected tone arrives on the command as
      :attr:`SirenCommand.tone`.
    - ``supports_volume_set``: advertise volume control (0-100%); the
      commanded level arrives as :attr:`SirenCommand.volume_level`.
    - ``supports_duration``: advertise a runtime-in-seconds parameter; the
      requested duration arrives as :attr:`SirenCommand.duration`.
    """

    entity_type: ControllableEntityType = ControllableEntityType.SIREN  # pyright: ignore[reportIncompatibleVariableOverride]
    available_tones: list[str] | None = None
    supports_volume_set: bool = False
    supports_duration: bool = False
    optimistic: bool = False


@dataclass(frozen=True, kw_only=True)
class LockCommand(ServentCommand):
    """Desired-state command for a lock entity.

    Partial intent: ``action`` is one of ``"lock"`` / ``"unlock"`` / ``"open"``
    (``"open"`` only when ``LockConfig.supports_open=True``). ``code`` carries
    the user-supplied code when ``LockConfig.code_format`` is set; it is
    ``None`` when no code was provided (and on unlock/lock actions that do not
    require a code). Unknown keys from the component are ignored.
    """

    action: Literal["lock", "unlock", "open"] | None = None
    code: str | None = None


@dataclass(frozen=True, kw_only=True)
class ValveCommand(ServentCommand):
    """Desired-state command for a valve entity.

    Mirrors the cover command contract: ``action`` controls open/close/stop;
    ``position`` (0-100) is set when the user drags the position slider
    (requires ``ValveConfig.supports_position=True``).
    """

    action: Literal["open", "close", "stop"] | None = None
    position: int | None = None


@dataclass(frozen=True, kw_only=True)
class SirenCommand(ServentCommand):
    """Desired-state command for a siren entity.

    ``state`` is ``True`` for ``turn_on``, ``False`` for ``turn_off``.
    ``tone``, ``volume_level``, and ``duration`` are only set when
    the corresponding feature was advertised by the config and the
    HA service call included them.
    """

    state: bool | None = None
    tone: str | None = None
    volume_level: int | None = None
    duration: int | None = None


type CommandCallback[TCommand: ServentCommand] = Callable[[TCommand], None | Awaitable[None]]
