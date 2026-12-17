import asyncio
import datetime
import inspect
from dataclasses import dataclass
from typing import Any, ParamSpec

from serde import to_dict
from servents.data_model.derived_consts import (
    BinarySensorDeviceClass,
    ButtonDeviceClass,
    EntityCategory,
    NumberDeviceClass,
    NumberMode,
    SensorDeviceClass,
    SensorStateClass,
    SwitchDeviceClass,
)
from servents.data_model.entity_configs import (
    BinarySensorConfig,
    ButtonConfig,
    DeviceConfig,
    EntityConfig,
    NumberConfig,
    SelectConfig,
    SensorConfig,
    SwitchConfig,
    ThresholdBinarySensorConfig,
)

from domovoy.applications import AppBaseWithoutConfig
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.logging import get_logger
from domovoy.core.utils import strip_none_and_enums_from_containers
from domovoy.plugins import callbacks, hass, meta
from domovoy.plugins.callbacks.event_listener_callbacks import EventListenerCallback
from domovoy.plugins.hass.entity_id import EntityID
from domovoy.plugins.plugins import AppPlugin

from .controllable import (
    SERVENT_ENTITY_COMMAND_EVENT,
    ClimateCommand,
    ClimateConfig,
    ClimateTemperatureUnit,
    CommandCallback,
    CoverCommand,
    CoverConfig,
    CoverDeviceClass,
    FanCommand,
    FanConfig,
    LightCommand,
    LightConfig,
    LockCommand,
    LockConfig,
    SirenCommand,
    SirenConfig,
    ValveCommand,
    ValveConfig,
    ValveDeviceClass,
)
from .datetime_entities import DateConfig, DatetimeConfig, TimeConfig
from .descriptors import (
    ServentDeclarativeCreationError,
    ServentEntityDef,
    collect_servent_defs,
)
from .entities import (
    DEFAULT_COMMAND_ACK_TIMEOUT,
    OnChangeCallback,
    ServEntBinarySensor,
    ServEntButton,
    ServEntClimate,
    ServEntControllableEntity,
    ServEntCover,
    ServEntDate,
    ServEntDatetime,
    ServEntEntity,
    ServEntEvent,
    ServEntFan,
    ServEntLight,
    ServEntLock,
    ServEntNumber,
    ServEntSelect,
    ServEntSensor,
    ServEntSiren,
    ServEntSwitch,
    ServEntText,
    ServEntThresholdBinarySensor,
    ServEntTime,
    ServEntValve,
)
from .event import EventConfig
from .event import EventEntityType as EventEntityType
from .exceptions import (
    ServentCreationTimeoutError,
    ServentInvalidConfigurationError,
    ServentMissingRegistrationError,
    ServentNotFoundError,
    ServentRemovalError,
)
from .sensor_units import SensorUnits as SensorUnits
from .sensor_units import validate_sensor_unit
from .text import TextConfig, TextMode

_logger = get_logger("servents")
P = ParamSpec("P")
_SERVENT_REGISTRY_UNIQUE_ID_PREFIX = "sensor-"


def _servent_registry_unique_id(servent_id: str) -> str:
    """Return the frozen ServEnts component registry unique_id."""
    return f"{_SERVENT_REGISTRY_UNIQUE_ID_PREFIX}{servent_id}"


def _servent_id_from_registry_unique_id(unique_id: str | None) -> str | None:
    """Return a servent_id from a ServEnts registry unique_id."""
    if unique_id is None:
        return None
    if unique_id.startswith(_SERVENT_REGISTRY_UNIQUE_ID_PREFIX):
        return unique_id.removeprefix(_SERVENT_REGISTRY_UNIQUE_ID_PREFIX)
    return unique_id


@dataclass(kw_only=True)
class ExtraConfig:
    device_config: DeviceConfig | None = None
    wait_for_creation: bool = True
    # Opt this entity out of the engine's auto-unavailable behavior.
    # When False, the engine will NOT mark this entity unavailable when the
    # owning app enters FAILED/TERMINATED. The entity's own set_unavailable()
    # still works regardless.
    auto_unavailable: bool = True
    # Control whether the ServEnts component restores this entity's last known
    # state after a Home Assistant restart. True (default) restores the prior
    # value; False starts from ``default_state`` instead. The calendar-versioned
    # data model carries this flag natively on every EntityConfig.
    restore_state: bool = True
    # Declare the entity's previous servent_id(s) so the component
    # can migrate the Home Assistant entity-registry unique_id (and with it the
    # entity's history, customizations, and area/label assignments) instead of
    # orphaning the old entity and minting a brand-new one. This is a
    # DECLARATIVE, IDEMPOTENT hint, not an imperative rename:
    #   - it rides the ``servents.create_entity`` payload as
    #     ``previous_servent_ids`` (only sent when non-empty), each id prefixed
    #     with the app name exactly like ``servent_id`` so the component can
    #     rebuild the old unique_id (``sensor-<app_name>-<old_id>``);
    #   - it is harmless to leave in place after the migration has happened —
    #     the old id no longer exists, so the component treats it as a no-op;
    #   - it is never destructive from the Domovoy side: Domovoy only *asks* the
    #     component to migrate; if BOTH the old and the new ids resolve to live
    #     registry entries the component refuses and logs (it never deletes).
    # Workflow: add ``previous_servent_ids=["old"]`` -> deploy (component
    # migrates the registry) -> remove it on the next edit. See
    # docs/source/guides/servents.md.
    previous_servent_ids: list[str] | None = None


class ServentsPlugin(AppPlugin):
    __hass: hass.HassPlugin
    __callbacks: callbacks.CallbacksPlugin
    __meta: meta.MetaPlugin

    def __init__(
        self,
        name: str,
        wrapper: AppWrapper,
    ) -> None:
        super().__init__(name, wrapper)

    def prepare(self) -> None:
        super().prepare()
        self.__callbacks = self._wrapper.get_pluginx(callbacks.CallbacksPlugin)
        self.__hass = self._wrapper.get_pluginx(hass.HassPlugin)
        self.__meta = self._wrapper.get_pluginx(meta.MetaPlugin)

    def post_prepare(self) -> None:
        self.__default_device_for_app = DeviceConfig(
            device_id=self.__meta.get_app_name(),
            name=self.__meta.get_app_name(),
            model=self.__meta.get_app_name(),
            manufacturer=f"{self.__meta.get_module_name()}/{self.__meta.get_class_name()}",
            version="Domovoy",
        )
        self.__entities: dict[str, ServEntEntity[Any]] = {}

    def get_default_device_for_app(self) -> DeviceConfig:
        return self.__default_device_for_app

    def set_default_device_for_app(self, device_config: DeviceConfig) -> None:
        self.__default_device_for_app = device_config

    def update_default_device_name_for_app(
        self,
        name: str,
    ) -> None:
        self.__default_device_for_app.name = name

    def _register_entity(
        self,
        entity: ServEntEntity[Any],
        creation_config: ExtraConfig | None = None,
    ) -> None:
        """Track a created entity in this app's inventory.

        the per-entity ``auto_unavailable`` opt-out from
        ``creation_config`` is stamped onto the wrapper here so the engine
        lifecycle hook can honor it without re-reading creation configs.
        """
        if not hasattr(self, "_ServentsPlugin__entities"):
            self.__entities = {}
        if creation_config is not None:
            entity.auto_unavailable = creation_config.auto_unavailable
        self.__entities[entity.entity_config.servent_id] = entity

    def get_owned_entities(self) -> list[ServEntEntity[Any]]:
        """Return the live entity wrappers created by this app.

        The engine's lifecycle hook uses this to find which entities to mark
        unavailable when the app fails or terminates.
        """
        if not hasattr(self, "_ServentsPlugin__entities"):
            return []
        return list(self.__entities.values())

    async def create_declared_entities(self, app: AppBaseWithoutConfig) -> None:
        """Create every declarative entity descriptor on ``app``.

        Called by the engine *before* ``app.initialize()``. All declared
        entities are created concurrently with :func:`asyncio.gather` and then
        bound onto the app instance under their declared attribute names, so the
        app can use ``self.<attr>`` from the first line of ``initialize()``.

        Failure semantics: if any declared entity fails to create, this raises a
        :class:`ServentDeclarativeCreationError` naming the failing descriptor.
        Because the engine calls this on the initialize path, that surfaces as an
        app initialization failure (FAILED state) — matching the semantics of an
        exception raised inside ``initialize()`` itself. Successfully-created
        entities are still bound and tracked in the inventory, so the engine's
        auto-unavailable / cleanup lifecycle sees them.

        The declarative layer is pure sugar over the imperative ``create_*``
        API; no creation logic is duplicated here.
        """
        # Prefer the collected mapping cached on the class by __init_subclass__;
        # fall back to a fresh MRO walk for defensiveness (e.g. instances built
        # via object.__new__ in tests, or exotic class construction paths).
        defs: dict[str, ServentEntityDef] = getattr(type(app), "__servent_defs__", None) or collect_servent_defs(
            type(app),
        )
        if not defs:
            return

        # Stable ordering so gather results line up with attribute names and
        # error messages are deterministic.
        ordered = sorted(defs.items(), key=lambda kv: kv[0])

        async def _create_one(attr_name: str, definition: ServentEntityDef) -> ServEntEntity[Any]:
            try:
                return await definition.create(self, app)
            except Exception as exc:
                # Re-raise with the descriptor name so the aggregate error and
                # the app-FAILED log point at the exact declaration.
                msg = (
                    f"Failed to create declarative servent entity "
                    f"'{attr_name}' (servent_id={definition.servent_id!r}): {exc}"
                )
                raise ServentDeclarativeCreationError(msg) from exc

        results = await asyncio.gather(
            *(_create_one(name, definition) for name, definition in ordered),
            return_exceptions=True,
        )

        # Bind every successfully-created entity onto the instance so partial
        # progress is still usable/inventoried, then raise the first failure.
        first_error: BaseException | None = None
        for (_attr_name, definition), result in zip(ordered, results, strict=True):
            if isinstance(result, BaseException):
                if first_error is None:
                    first_error = result
                continue
            # Route through the descriptor's __set__ (data descriptor) so
            # attribute access returns the bound wrapper.
            definition.__set__(app, result)

        if first_error is not None:
            raise first_error

    def list_entities(self) -> list[dict[str, Any]]:
        """Return entities created by this app.

        Each entry includes:
        - servent_id: the unique identifier
        - entity_type: the type of entity (sensor, switch, etc.)
        - name: display name
        - device_id: the device this entity belongs to
        - entity_id: the Home Assistant entity id, when registered
        - is_registered: whether HA currently knows about the entity
        - is_disabled: whether the HA entity-registry entry is disabled
        - registration_status: registered, disabled, not_loaded, state_only,
          or missing
        """
        registry_entries_by_servent_id = {}
        try:
            for entry in self.__hass.registry.all_entities():
                if entry.platform != "servents":
                    continue
                servent_id = _servent_id_from_registry_unique_id(entry.unique_id)
                if servent_id is not None:
                    registry_entries_by_servent_id[servent_id] = entry
        except Exception:  # noqa: S110
            # The HA registry cache can be unavailable briefly during startup.
            # Live state-cache matches below still provide a useful fallback.
            pass

        result = []
        for entity in self.__entities.values():
            servent_id = entity.entity_config.servent_id
            try:
                live_entity_ids = self.__hass.get_entity_id_by_attribute(
                    "servent_id",
                    servent_id,
                )
            except Exception:
                live_entity_ids = []

            live_entity_id = str(live_entity_ids[0]) if live_entity_ids else None
            registry_entry = registry_entries_by_servent_id.get(servent_id)
            registry_entity_id = str(registry_entry.entity_id) if registry_entry is not None else None
            entity_id = live_entity_id or registry_entity_id

            if registry_entry is not None:
                is_disabled = registry_entry.is_disabled
                registration_status = "disabled" if is_disabled else "registered"
                if not is_disabled and live_entity_id is None:
                    registration_status = "not_loaded"
                is_registered = True
            elif live_entity_id is not None:
                # A live state proves HA loaded the entity even if the registry
                # snapshot has not caught up with the creation event yet.
                is_disabled = False
                is_registered = True
                registration_status = "state_only"
            else:
                is_disabled = False
                is_registered = False
                registration_status = "missing"

            result.append(
                {
                    "servent_id": servent_id,
                    "entity_type": str(entity.type),
                    "name": entity.entity_config.name,
                    "device_id": entity.device_config.device_id,
                    "entity_id": entity_id,
                    "is_registered": is_registered,
                    "is_disabled": is_disabled,
                    "registration_status": registration_status,
                },
            )
        return result

    async def enable_reload_button(self) -> ServEntButton:
        return await self.listen_button_press(
            self.__reload_callback,
            button_name="Restart App",
            event_name_to_fire="AppRestartRequested",
            device_class="restart",
            entity_category="diagnostic",
            disabled_by_default=True,
        )

    async def __reload_callback(self) -> None:
        self._wrapper.logger.info("Restarting App from Servent Button")
        await self.__meta.restart_app()

    def _prefix_servent_id(self, servent_id: str, entity_config: EntityConfig, *, is_global: bool) -> str:
        """Apply the same app-name prefix ``_create_entity`` applies to ``servent_id``.

        Entity migration uses this for ``previous_servent_ids`` so the migration
        declaration on the wire uses IDENTICAL prefixing to the live entity —
        the component rebuilds the old unique_id (``sensor-<prefixed_id>``) from
        it. Kept as a single helper so the two prefix rules can never drift.
        """
        if is_global:
            return f"global-{entity_config.app_name}-{servent_id}"
        return f"{entity_config.app_name}-{servent_id}"

    async def _create_entity(
        self,
        entity_config: EntityConfig,
        device_config: DeviceConfig | None,
        *,
        wait_for_creation: bool,
        restore_state: bool = True,
        previous_servent_ids: list[str] | None = None,
    ) -> None:
        device_config = device_config or self.__default_device_for_app

        if device_config.app_name is None:
            if not device_config.is_global:
                device_config.app_name = self.__meta.get_app_name()
            else:
                raise ServentInvalidConfigurationError(
                    "Device Config must include app_name if 'is_global' is set to true",
                )

        if device_config.is_global:
            entity_config.app_name = device_config.app_name
        elif entity_config.app_name is None:
            entity_config.app_name = self.__meta.get_app_name()

        # Capture the un-prefixed previous ids' prefixed form while
        # entity_config.app_name / device_config.is_global still describe THIS
        # entity, before servent_id itself is overwritten below.
        prefixed_previous_ids: list[str] = [
            self._prefix_servent_id(previous_id, entity_config, is_global=device_config.is_global)
            for previous_id in (previous_servent_ids or [])
        ]

        if device_config.is_global:
            entity_config.servent_id = f"global-{device_config.app_name}-{entity_config.servent_id}"

        else:
            entity_config.servent_id = f"{entity_config.app_name}-{entity_config.servent_id}"

        entity_config.restore_state = restore_state
        entity_config.previous_servent_ids = prefixed_previous_ids or None

        entity_config_dict: dict[str, Any] = strip_none_and_enums_from_containers(to_dict(entity_config))  # type: ignore
        device_config_dict: dict[str, Any] = strip_none_and_enums_from_containers(to_dict(device_config))  # type: ignore

        entity_config_dict["device_definition"] = device_config_dict

        await self.__hass.services.servents.create_entity(
            entities=[entity_config_dict],
        )

        if wait_for_creation:
            entities = self.__hass.get_entity_id_by_attribute(
                "servent_id",
                entity_config.servent_id,
            )

            if any(entities):
                return

            if self._wrapper.status != AppStatus.RUNNING:
                # Poll during startup (event callbacks are not yet active).
                count = 0
                while not any(entities) and count < 50:
                    await asyncio.sleep(0.1)
                    entities = self.__hass.get_entity_id_by_attribute(
                        "servent_id",
                        entity_config.servent_id,
                    )
                    count += 1

                if not any(entities):
                    # Do NOT raise here: an entity that is disabled in Home
                    # Assistant never enters the state cache, so during mass
                    # startup this timeout is expected and must not fail the
                    # app (raising here took down 9 production apps whose
                    # reload buttons were disabled). The RUNNING path still
                    # raises ServentCreationTimeoutError for interactive use.
                    _logger.warning(
                        "Servent entity '{servent_id}' was not observed within the startup timeout. "
                        "It may be disabled in Home Assistant or HA may still be starting; continuing.",
                        servent_id=entity_config.servent_id,
                    )
                return

            entity_created = asyncio.Event()

            def entity_created_callback(*, data: dict[str, Any]) -> None:
                new_state = data.get("new_state") or {}
                attributes = new_state.get("attributes", {})
                if attributes.get("servent_id") == entity_config.servent_id:
                    entity_created.set()

            callback_id = self.__callbacks.listen_event("state_changed", entity_created_callback)
            try:
                entities = self.__hass.get_entity_id_by_attribute(
                    "servent_id",
                    entity_config.servent_id,
                )
                if any(entities):
                    entity_created.set()

                # Translate raw TimeoutError into the documented Domovoy
                # exception so callers see a consistent failure type.
                try:
                    await asyncio.wait_for(entity_created.wait(), timeout=5)
                except TimeoutError as exc:
                    msg = f"Servent entity '{entity_config.servent_id}' was not created within 5 seconds"
                    raise ServentCreationTimeoutError(msg) from exc

            finally:
                self.__callbacks.cancel_callback(callback_id)

    def _breakout_creation_config(
        self,
        creation_config: ExtraConfig | None,
    ) -> tuple[DeviceConfig, bool, bool, list[str] | None]:
        device_config = creation_config.device_config if creation_config else None
        wait_for_creation = creation_config.wait_for_creation if creation_config else True
        restore_state = creation_config.restore_state if creation_config else True
        # Rename/migration declaration (None when not renaming).
        previous_servent_ids = creation_config.previous_servent_ids if creation_config else None
        device_config = device_config or self.__default_device_for_app

        return device_config, wait_for_creation, restore_state, previous_servent_ids

    def _setup_entity_on_change(
        self,
        entity: ServEntEntity[Any],
        on_change: OnChangeCallback | None,
    ) -> None:
        """Set up an on_change callback for a servent entity.

        Injects the callbacks plugin and registers the callback if provided.
        """
        # Inject the callbacks plugin so the entity can use listen_state
        entity._set_callbacks_plugin(self.__callbacks)  # noqa: SLF001

        # Register the callback if one was provided. Tolerate the entity not yet
        # being resolvable in the state cache (disabled-by-default entity, or
        # wait_for_creation=False) exactly like the creation path tolerates the
        # startup timeout — otherwise a plausible, documented config would crash
        # app init and take the whole app to FAILED.
        if on_change is not None:
            try:
                entity.on_change(on_change)
            except ServentMissingRegistrationError:
                self._wrapper.logger.warning(
                    "on_change for servent '{servent_id}' was not registered: the entity is not"
                    " yet present in the state cache (disabled in HA, or created with"
                    " wait_for_creation=False). The callback will not fire for this entity.",
                    servent_id=entity.entity_config.servent_id,
                )

    async def create_sensor(
        self,
        servent_id: str,
        name: str,
        *,
        default_state: str | bool | float | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        device_class: SensorDeviceClass | None = None,
        unit_of_measurement: str | None = None,
        state_class: SensorStateClass | None = None,
        options: list[str] | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntSensor:
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        # Validate unit/device_class combo before any HA service call.
        validate_sensor_unit(device_class, unit_of_measurement, servent_id=servent_id)

        entity_config = SensorConfig(
            servent_id=servent_id,
            name=name,
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            device_class=device_class,
            unit_of_measurement=unit_of_measurement,
            state_class=state_class,
            options=options,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntSensor(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
        )
        self._register_entity(entity, creation_config)
        return entity

    async def create_threshold_binary_sensor(
        self,
        servent_id: str,
        name: str,
        entity_id: EntityID,
        *,
        lower: float | None = None,
        upper: float | None = None,
        hysteresis: float = 0.0,
        default_state: bool | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        device_class: BinarySensorDeviceClass | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntThresholdBinarySensor:
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = ThresholdBinarySensorConfig(
            servent_id=servent_id,
            name=name,
            entity_id=str(entity_id),
            lower=lower,
            upper=upper,
            hysteresis=hysteresis,
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            device_class=device_class,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntThresholdBinarySensor(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
        )
        self._register_entity(entity, creation_config)
        return entity

    async def create_binary_sensor(
        self,
        servent_id: str,
        name: str,
        *,
        default_state: bool | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        device_class: BinarySensorDeviceClass | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntBinarySensor:
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = BinarySensorConfig(
            servent_id=servent_id,
            name=name,
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            device_class=device_class,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntBinarySensor(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
        )
        self._register_entity(entity, creation_config)
        return entity

    async def create_number(
        self,
        servent_id: str,
        name: str,
        mode: NumberMode,
        *,
        default_state: float | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        device_class: NumberDeviceClass | None = None,
        unit_of_measurement: str | None = None,
        min_value: float | None = None,
        max_value: float | None = None,
        step: float | None = None,
        on_change: OnChangeCallback | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntNumber:
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = NumberConfig(
            servent_id=servent_id,
            name=name,
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            device_class=device_class,
            unit_of_measurement=unit_of_measurement,
            mode=mode,
            min_value=min_value,
            max_value=max_value,
            step=step,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntNumber(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
        )
        self._setup_entity_on_change(entity, on_change)
        self._register_entity(entity, creation_config)
        return entity

    async def create_select(
        self,
        servent_id: str,
        name: str,
        options: list[str],
        *,
        default_state: str | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        on_change: OnChangeCallback | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntSelect:
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = SelectConfig(
            servent_id=servent_id,
            name=name,
            options=options,
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntSelect(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
        )
        self._setup_entity_on_change(entity, on_change)
        self._register_entity(entity, creation_config)
        return entity

    async def create_text(
        self,
        servent_id: str,
        name: str,
        *,
        mode: TextMode | str = TextMode.TEXT,
        min_length: int | None = None,
        max_length: int | None = None,
        pattern: str | None = None,
        default_state: str | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        on_change: OnChangeCallback | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntText:
        """Create a free-text input entity on the HA dashboard.

        The entity appears as an editable text field (or masked password field)
        in Home Assistant.  When the user changes the value from the dashboard,
        the ``on_change`` callback is invoked with the new and old string values.

        Args:
            servent_id: Unique identifier for this entity (app-name prefix added
                automatically unless ``app_name`` is set and ``is_global`` is used
                in ``creation_config.device_config``).
            name: Display name shown in the HA UI.
            mode: ``TextMode.TEXT`` (default) for a plain text input, or
                ``TextMode.PASSWORD`` for a masked password field.
            min_length: Minimum accepted string length.  Validated client-side
                in ``set_to()`` before the service call.
            max_length: Maximum accepted string length.  Validated client-side
                in ``set_to()`` before the service call.
            pattern: Optional regex pattern the value must match (Python
                ``re.fullmatch`` semantics).  Validated client-side in
                ``set_to()``.
            default_state: Initial value set when the entity is first created.
            fixed_attributes: Static attributes sent with every state update.
            entity_category: ``"config"`` or ``"diagnostic"`` to affect display
                grouping in the HA UI.
            disabled_by_default: When ``True``, the entity starts disabled in
                HA and must be manually enabled.
            app_name: Override the app-name prefix used in the servent_id.
            on_change: Callback invoked with ``(new: str | None, old: str | None)``
                when the entity state changes.  Accepts sync or async callables.
            creation_config: Advanced creation options (custom device, wait
                behaviour, auto-unavailable opt-out).

        Returns:
            A :class:`ServEntText` wrapper with ``set_to(str)`` / ``get_state() -> str | None``
            methods and full ``on_change`` / availability support.

        Raises:
            :class:`~domovoy.plugins.servents.exceptions.ServentInvalidConfigurationError`:
                Invalid combination of ``min_length`` / ``max_length``.
            :class:`~domovoy.plugins.servents.exceptions.ServentCreationTimeoutError`:
                Entity was not observed in HA within the creation timeout.

        """
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = TextConfig(
            servent_id=servent_id,
            name=name,
            mode=str(mode),  # type: ignore[arg-type]
            min_length=min_length,
            max_length=max_length,
            pattern=pattern,
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntText(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
        )
        self._setup_entity_on_change(entity, on_change)
        self._register_entity(entity, creation_config)
        return entity

    async def create_date(
        self,
        servent_id: str,
        name: str,
        *,
        default_state: datetime.date | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        on_change: OnChangeCallback | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntDate:
        """Create a date-picker input entity on the HA dashboard.

        The entity appears as an editable date field in Home Assistant.  When
        the user changes the value from the dashboard, the ``on_change``
        callback is invoked with the new and old ``datetime.date`` values.

        Args:
            servent_id: Unique identifier for this entity (app-name prefix added
                automatically unless using ``creation_config.device_config``
                with ``is_global=True``).
            name: Display name shown in the HA UI.
            default_state: Initial ``datetime.date`` value set when the entity
                is first created.  Serialised to ``"YYYY-MM-DD"``.
            fixed_attributes: Static attributes sent with every state update.
            entity_category: ``"config"`` or ``"diagnostic"`` to affect display
                grouping in the HA UI.
            disabled_by_default: When ``True``, the entity starts disabled in
                HA and must be manually enabled.
            app_name: Override the app-name prefix used in the servent_id.
            on_change: Callback invoked with ``(new: datetime.date | None,
                old: datetime.date | None)`` when the entity state changes.
                Accepts sync or async callables.
            creation_config: Advanced creation options (custom device, wait
                behaviour, auto-unavailable opt-out).

        Returns:
            A :class:`ServEntDate` wrapper with ``set_to(datetime.date)`` /
            ``get_state() -> datetime.date | None`` methods and full
            ``on_change`` / availability support.

        Raises:
            :class:`~domovoy.plugins.servents.exceptions.ServentCreationTimeoutError`:
                Entity was not observed in HA within the creation timeout.

        """
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        default_state_str: str | None = default_state.isoformat() if default_state is not None else None

        entity_config = DateConfig(
            servent_id=servent_id,
            name=name,
            default_state=default_state_str,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntDate(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
        )
        self._setup_entity_on_change(entity, on_change)
        self._register_entity(entity, creation_config)
        return entity

    async def create_time(
        self,
        servent_id: str,
        name: str,
        *,
        default_state: datetime.time | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        on_change: OnChangeCallback | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntTime:
        """Create a time-picker input entity on the HA dashboard.

        The entity appears as an editable time field in Home Assistant.  When
        the user changes the value from the dashboard, the ``on_change``
        callback is invoked with the new and old ``datetime.time`` values.

        Args:
            servent_id: Unique identifier for this entity (app-name prefix added
                automatically unless using ``creation_config.device_config``
                with ``is_global=True``).
            name: Display name shown in the HA UI.
            default_state: Initial ``datetime.time`` value set when the entity
                is first created.  Serialised to ``"HH:MM:SS"``.
            fixed_attributes: Static attributes sent with every state update.
            entity_category: ``"config"`` or ``"diagnostic"`` to affect display
                grouping in the HA UI.
            disabled_by_default: When ``True``, the entity starts disabled in
                HA and must be manually enabled.
            app_name: Override the app-name prefix used in the servent_id.
            on_change: Callback invoked with ``(new: datetime.time | None,
                old: datetime.time | None)`` when the entity state changes.
                Accepts sync or async callables.
            creation_config: Advanced creation options (custom device, wait
                behaviour, auto-unavailable opt-out).

        Returns:
            A :class:`ServEntTime` wrapper with ``set_to(datetime.time)`` /
            ``get_state() -> datetime.time | None`` methods and full
            ``on_change`` / availability support.

        Raises:
            :class:`~domovoy.plugins.servents.exceptions.ServentCreationTimeoutError`:
                Entity was not observed in HA within the creation timeout.

        """
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        default_state_str: str | None = (
            default_state.replace(tzinfo=None).isoformat() if default_state is not None else None
        )

        entity_config = TimeConfig(
            servent_id=servent_id,
            name=name,
            default_state=default_state_str,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntTime(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
        )
        self._setup_entity_on_change(entity, on_change)
        self._register_entity(entity, creation_config)
        return entity

    async def create_datetime(
        self,
        servent_id: str,
        name: str,
        *,
        default_state: datetime.datetime | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        on_change: OnChangeCallback | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntDatetime:
        """Create a datetime-picker input entity on the HA dashboard.

        The entity appears as an editable datetime field in Home Assistant.
        When the user changes the value from the dashboard, the ``on_change``
        callback is invoked with the new and old timezone-aware
        ``datetime.datetime`` values.

        Timezone handling:
            The entity uses the app's configured timezone (from
            ``meta.get_config_tz()``).  Naive ``default_state`` values and
            naive values passed to ``set_to()`` are localised to that timezone.
            ``get_state()`` always returns a tz-aware datetime.

        Args:
            servent_id: Unique identifier for this entity (app-name prefix added
                automatically unless using ``creation_config.device_config``
                with ``is_global=True``).
            name: Display name shown in the HA UI.
            default_state: Initial ``datetime.datetime`` value set when the
                entity is first created.  Naive datetimes are localised to the
                app's configured timezone.  Serialised to ISO-8601 with offset.
            fixed_attributes: Static attributes sent with every state update.
            entity_category: ``"config"`` or ``"diagnostic"`` to affect display
                grouping in the HA UI.
            disabled_by_default: When ``True``, the entity starts disabled in
                HA and must be manually enabled.
            app_name: Override the app-name prefix used in the servent_id.
            on_change: Callback invoked with ``(new: datetime.datetime | None,
                old: datetime.datetime | None)`` when the entity state changes.
                Both values are timezone-aware.  Accepts sync or async callables.
            creation_config: Advanced creation options (custom device, wait
                behaviour, auto-unavailable opt-out).

        Returns:
            A :class:`ServEntDatetime` wrapper with
            ``set_to(datetime.datetime)`` / ``get_state() -> datetime.datetime | None``
            methods and full ``on_change`` / availability support.

        Raises:
            :class:`~domovoy.plugins.servents.exceptions.ServentCreationTimeoutError`:
                Entity was not observed in HA within the creation timeout.

        """
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        # Resolve the app's configured timezone so the wrapper can localise
        # naive datetimes.  Falls back to UTC if the meta plugin is unavailable.
        try:
            tz: datetime.tzinfo = self.__meta.get_config_tz()
        except Exception:
            tz = datetime.UTC

        default_state_str: str | None = None
        if default_state is not None:
            # Localise naive default values before serialisation.
            if default_state.tzinfo is None:
                default_state = default_state.replace(tzinfo=tz)
            default_state_str = default_state.isoformat()

        entity_config = DatetimeConfig(
            servent_id=servent_id,
            name=name,
            default_state=default_state_str,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntDatetime(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
            tz=tz,
        )
        self._setup_entity_on_change(entity, on_change)
        self._register_entity(entity, creation_config)
        return entity

    async def create_event(
        self,
        servent_id: str,
        name: str,
        event_types: list[str],
        *,
        device_class: str | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntEvent:
        """Create a stateless ``event`` platform entity on the HA dashboard.

        The entity appears in the HA UI with a history of trigger timestamps.
        Each call to :meth:`ServEntEvent.trigger` advances the entity's state to
        the current ISO-8601 timestamp and records an event in the HA history —
        no binary flip required.

        Args:
            servent_id: Unique identifier for this entity (app-name prefix added
                automatically unless using ``creation_config.device_config``
                with ``is_global=True``).
            name: Display name shown in the HA UI.
            event_types: Non-empty list of allowed event type strings
                (e.g. ``["pressed", "held"]``).  Validated at construction time
                and enforced client-side in :meth:`ServEntEvent.trigger`.
            device_class: Optional ``EventDeviceClass`` string (e.g.
                ``"doorbell"``, ``"button"``, ``"motion"``).  When set, the HA
                UI applies the matching icon and category label.
            fixed_attributes: Static attributes sent with every trigger.
            entity_category: ``"config"`` or ``"diagnostic"`` to affect display
                grouping in the HA UI.
            disabled_by_default: When ``True``, the entity starts disabled in
                HA and must be manually enabled.
            app_name: Override the app-name prefix used in the servent_id.
            creation_config: Advanced creation options (custom device, wait
                behaviour, auto-unavailable opt-out).

        Returns:
            A :class:`ServEntEvent` wrapper with
            :meth:`~ServEntEvent.trigger` (fires the event) and standard
            availability support (:meth:`~ServEntEntity.set_unavailable` /
            :meth:`~ServEntEntity.set_available`).

        Raises:
            :class:`ValueError`: ``event_types`` is empty or contains invalid
                (blank) strings — raised immediately at construction time.
            :class:`~domovoy.plugins.servents.exceptions.ServentCreationTimeoutError`:
                Entity was not observed in HA within the creation timeout.

        Example::

            self.doorbell = await self.servents.create_event(
                servent_id="doorbell",
                name="Doorbell",
                event_types=["pressed", "held"],
                device_class="doorbell",
            )
            await self.doorbell.trigger("pressed", attributes={"confidence": 0.93})

        """
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = EventConfig(
            servent_id=servent_id,
            name=name,
            event_types=event_types,
            device_class=device_class,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntEvent(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
        )
        self._register_entity(entity, creation_config)
        return entity

    async def _create_button(
        self,
        servent_id: str,
        name: str,
        event: str,
        *,
        event_data: dict[str, Any] | None = None,
        default_state: str | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        device_class: ButtonDeviceClass | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntButton:
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = ButtonConfig(
            servent_id=servent_id,
            name=name,
            event=event,
            event_data=event_data or {},
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            device_class=device_class,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntButton(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
        )
        self._register_entity(entity, creation_config)
        return entity

    async def create_switch(
        self,
        servent_id: str,
        name: str,
        *,
        default_state: bool | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        device_class: SwitchDeviceClass | None = None,
        on_change: OnChangeCallback | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntSwitch:
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = SwitchConfig(
            servent_id=servent_id,
            name=name,
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            device_class=device_class,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntSwitch(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
        )
        self._setup_entity_on_change(entity, on_change)
        self._register_entity(entity, creation_config)
        return entity

    async def create_light(
        self,
        servent_id: str,
        name: str,
        on_command: CommandCallback[LightCommand],
        *,
        supports_brightness: bool = False,
        optimistic: bool = False,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
        default_state: bool | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntLight:
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = LightConfig(
            servent_id=servent_id,
            name=name,
            supports_brightness=supports_brightness,
            optimistic=optimistic,
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntLight(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
            on_command,
            self._wrapper.logger,
            ack_timeout=ack_timeout,
        )
        self._register_command_listener(entity)
        self._register_entity(entity, creation_config)
        return entity

    async def create_cover(
        self,
        servent_id: str,
        name: str,
        on_command: CommandCallback[CoverCommand],
        *,
        supports_position: bool = False,
        supports_stop: bool = False,
        optimistic: bool = False,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
        device_class: CoverDeviceClass | None = None,
        default_state: str | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntCover:
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = CoverConfig(
            servent_id=servent_id,
            name=name,
            device_class=device_class,
            supports_position=supports_position,
            supports_stop=supports_stop,
            optimistic=optimistic,
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntCover(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
            on_command,
            self._wrapper.logger,
            ack_timeout=ack_timeout,
        )
        self._register_command_listener(entity)
        self._register_entity(entity, creation_config)
        return entity

    async def create_fan(
        self,
        servent_id: str,
        name: str,
        on_command: CommandCallback[FanCommand],
        *,
        supports_percentage: bool = False,
        preset_modes: list[str] | None = None,
        optimistic: bool = False,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
        default_state: bool | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntFan:
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = FanConfig(
            servent_id=servent_id,
            name=name,
            supports_percentage=supports_percentage,
            preset_modes=preset_modes,
            optimistic=optimistic,
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntFan(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
            on_command,
            self._wrapper.logger,
            ack_timeout=ack_timeout,
        )
        self._register_command_listener(entity)
        self._register_entity(entity, creation_config)
        return entity

    async def create_climate(
        self,
        servent_id: str,
        name: str,
        on_command: CommandCallback[ClimateCommand],
        *,
        hvac_modes: list[str] | None = None,
        supports_target_temperature: bool = True,
        supports_target_temperature_range: bool = False,
        min_temp: float | None = None,
        max_temp: float | None = None,
        temp_step: float | None = None,
        fan_modes: list[str] | None = None,
        preset_modes: list[str] | None = None,
        swing_modes: list[str] | None = None,
        temperature_unit: ClimateTemperatureUnit = "C",
        optimistic: bool = False,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
        default_state: str | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntClimate:
        """Create a controllable ``climate`` / thermostat entity.

        The richest controllable platform. Home Assistant renders a full
        thermostat card; your ``on_command`` callback receives a
        :class:`~domovoy.plugins.servents.ClimateCommand` (partial intent —
        ``hvac_mode``, ``target_temperature``, ``target_temp_high`` /
        ``target_temp_low``, ``fan_mode``, ``preset_mode``, ``swing_mode``), and
        you confirm actual state (including out-of-band ``current_temperature``
        / ``current_humidity`` readings) with :meth:`ServEntClimate.report`.

        The advertised HA feature flags mirror this config: single-setpoint
        (``supports_target_temperature``) and range
        (``supports_target_temperature_range``) modes are **mutually
        exclusive** and validated at creation time; ``fan_modes`` /
        ``preset_modes`` / ``swing_modes`` advertise the matching feature only
        when non-empty.

        Args:
            servent_id: Unique identifier (app-name prefix added automatically).
            name: Display name shown in the HA UI.
            on_command: Callback receiving a ``ClimateCommand`` when HA changes
                mode, setpoint, fan/preset/swing mode. Sync or async.
            hvac_modes: HVAC modes the card offers (subset of ``off`` / ``heat``
                / ``cool`` / ``heat_cool`` / ``auto`` / ``dry`` / ``fan_only``).
                ``off`` is always included. Defaults to ``["off", "heat"]``.
            supports_target_temperature: Single-setpoint thermostat (default).
                Mutually exclusive with ``supports_target_temperature_range``.
            supports_target_temperature_range: Heat/cool range thermostat (two
                setpoints). Mutually exclusive with the single-target flag.
            min_temp: Lower bound of the settable temperature range.
            max_temp: Upper bound of the settable temperature range.
            temp_step: Temperature adjustment step on the card.
            fan_modes: Fan-mode picker options (advertises FAN_MODE feature).
            preset_modes: Preset picker options (advertises PRESET_MODE feature).
            swing_modes: Swing-mode picker options (advertises SWING_MODE feature).
            temperature_unit: ``"C"`` (default) or ``"F"``.
            optimistic: Apply the commanded state in HA immediately (still runs
                the callback and disables the ack timer).
            ack_timeout: Seconds to wait for ``report()`` before logging a
                no-ack warning (``0`` disables it). Default 30s.
            default_state: Initial hvac_mode when the entity is first created.
            fixed_attributes: Static attributes sent with every update.
            entity_category: ``"config"`` or ``"diagnostic"`` grouping.
            disabled_by_default: Start disabled in HA.
            app_name: Override the app-name prefix used in the servent_id.
            creation_config: Advanced creation options.

        Returns:
            A :class:`ServEntClimate` wrapper with ``report(...)`` and typed
            state accessors (``get_hvac_mode`` / ``get_current_temperature`` /
            ``get_target_temperature``).

        Raises:
            :class:`~domovoy.plugins.servents.exceptions.ServentInvalidConfigurationError`:
                Mutually-exclusive or otherwise invalid config combination.

        """
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        try:
            entity_config = ClimateConfig(
                servent_id=servent_id,
                name=name,
                hvac_modes=hvac_modes if hvac_modes is not None else ["off", "heat"],
                supports_target_temperature=supports_target_temperature,
                supports_target_temperature_range=supports_target_temperature_range,
                min_temp=min_temp,
                max_temp=max_temp,
                temp_step=temp_step,
                fan_modes=fan_modes,
                preset_modes=preset_modes,
                swing_modes=swing_modes,
                temperature_unit=temperature_unit,
                optimistic=optimistic,
                default_state=default_state,
                fixed_attributes=fixed_attributes or {},
                entity_category=entity_category,
                disabled_by_default=disabled_by_default,
                app_name=app_name,
            )
        except ValueError as exc:
            # Surface config-combination errors as the documented Domovoy type.
            raise ServentInvalidConfigurationError(str(exc)) from exc

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntClimate(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
            on_command,
            self._wrapper.logger,
            ack_timeout=ack_timeout,
        )
        self._register_command_listener(entity)
        self._register_entity(entity, creation_config)
        return entity

    async def create_lock(
        self,
        servent_id: str,
        name: str,
        on_command: CommandCallback[LockCommand],
        *,
        supports_open: bool = False,
        code_format: str | None = None,
        optimistic: bool = False,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
        default_state: str | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntLock:
        """Create a controllable ``lock`` servent entity.

        Presents a lock or gate in Home Assistant. HA renders a lock/unlock
        button (and optionally an open button when ``supports_open=True``).
        When ``code_format`` is set, the HA UI prompts the user for a code
        before issuing lock/unlock/open; the code arrives on the command as
        :attr:`~domovoy.plugins.servents.LockCommand.code`.

        Your ``on_command`` callback receives a :class:`LockCommand` with the
        requested ``action`` (``"lock"`` / ``"unlock"`` / ``"open"``) and the
        optional ``code``. After performing the physical action, call
        :meth:`~domovoy.plugins.servents.ServEntLock.report` to echo the
        actual state back to HA.

        Args:
            servent_id: Unique identifier (app-name prefix added automatically).
            name: Display name shown in the HA UI.
            on_command: Callback receiving a ``LockCommand`` when HA locks,
                unlocks, or opens the entity. Sync or async.
            supports_open: Advertise the OPEN feature (e.g. momentary gate
                release). Default ``False``.
            code_format: Regex pattern HA uses to prompt the user for a code.
                ``None`` (default) disables code entry.
            optimistic: Apply the commanded state in HA immediately (still
                runs the callback and disables the ack timer). Default ``False``.
            ack_timeout: Seconds to wait for ``report()`` before logging a
                no-ack warning (``0`` disables it). Default 30s.
            default_state: Initial lock state when the entity is first created.
            fixed_attributes: Static attributes sent with every update.
            entity_category: ``"config"`` or ``"diagnostic"`` grouping.
            disabled_by_default: Start disabled in HA.
            app_name: Override the app-name prefix used in the servent_id.
            creation_config: Advanced creation options.

        Returns:
            A :class:`ServEntLock` wrapper with ``report(state=...)`` and typed
            state accessors (``get_state()``, ``is_locked()``, ``is_unlocked()``).

        """
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = LockConfig(
            servent_id=servent_id,
            name=name,
            supports_open=supports_open,
            code_format=code_format,
            optimistic=optimistic,
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntLock(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
            on_command,
            self._wrapper.logger,
            ack_timeout=ack_timeout,
        )
        self._register_command_listener(entity)
        self._register_entity(entity, creation_config)
        return entity

    async def create_valve(
        self,
        servent_id: str,
        name: str,
        on_command: CommandCallback[ValveCommand],
        *,
        device_class: ValveDeviceClass | None = None,
        supports_position: bool = False,
        supports_stop: bool = False,
        optimistic: bool = False,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
        default_state: str | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntValve:
        """Create a controllable ``valve`` servent entity.

        Valves share HA's cover semantics (open/close/stop/set_position) but
        render as fluid controllers on the dashboard and are treated accordingly
        by HomeKit.

        Your ``on_command`` callback receives a :class:`ValveCommand` with the
        requested ``action`` (``"open"`` / ``"close"`` / ``"stop"``) and an
        optional ``position`` (0-100, when ``supports_position=True``). After
        performing the physical action, call
        :meth:`~domovoy.plugins.servents.ServEntValve.report` to echo the
        actual state back to HA.

        Args:
            servent_id: Unique identifier (app-name prefix added automatically).
            name: Display name shown in the HA UI.
            on_command: Callback receiving a ``ValveCommand`` when HA opens,
                closes, stops, or positions the valve. Sync or async.
            device_class: ``"water"`` or ``"gas"`` (HA ``ValveDeviceClass``).
            supports_position: Expose the ``set_position`` service (0-100%).
                Default ``False``.
            supports_stop: Expose the ``stop`` service. Default ``False``.
            optimistic: Apply the commanded state in HA immediately. Default
                ``False``.
            ack_timeout: Seconds to wait for ``report()`` before logging a
                no-ack warning (``0`` disables it). Default 30s.
            default_state: Initial valve state when the entity is first created.
            fixed_attributes: Static attributes sent with every update.
            entity_category: ``"config"`` or ``"diagnostic"`` grouping.
            disabled_by_default: Start disabled in HA.
            app_name: Override the app-name prefix used in the servent_id.
            creation_config: Advanced creation options.

        Returns:
            A :class:`ServEntValve` wrapper with ``report(state=..., position=...)``
            and typed ``get_state()``.

        """
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = ValveConfig(
            servent_id=servent_id,
            name=name,
            device_class=device_class,
            supports_position=supports_position,
            supports_stop=supports_stop,
            optimistic=optimistic,
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntValve(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
            on_command,
            self._wrapper.logger,
            ack_timeout=ack_timeout,
        )
        self._register_command_listener(entity)
        self._register_entity(entity, creation_config)
        return entity

    async def create_siren(
        self,
        servent_id: str,
        name: str,
        on_command: CommandCallback[SirenCommand],
        *,
        available_tones: list[str] | None = None,
        supports_volume_set: bool = False,
        supports_duration: bool = False,
        optimistic: bool = False,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
        default_state: bool | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntSiren:
        """Create a controllable ``siren`` servent entity.

        Sirens are binary on/off devices. When turned on from the HA UI,
        optional parameters may be sent: a tone, a volume level, and a
        duration — but only when the corresponding feature is advertised.

        Your ``on_command`` callback receives a :class:`SirenCommand` with
        ``state`` (``True`` = on, ``False`` = off) and optional ``tone``,
        ``volume_level``, and ``duration``. After performing the physical
        action, call :meth:`~domovoy.plugins.servents.ServEntSiren.report` to
        echo the actual state back to HA.

        Args:
            servent_id: Unique identifier (app-name prefix added automatically).
            name: Display name shown in the HA UI.
            on_command: Callback receiving a ``SirenCommand`` when HA turns
                the siren on or off. Sync or async.
            available_tones: Non-empty list advertises the TONES feature; the
                selected tone arrives as :attr:`SirenCommand.tone`. ``None``
                (default) disables tone selection.
            supports_volume_set: Advertise volume control (0-100%). Default
                ``False``.
            supports_duration: Advertise a runtime-in-seconds parameter.
                Default ``False``.
            optimistic: Apply the commanded state in HA immediately. Default
                ``False``.
            ack_timeout: Seconds to wait for ``report()`` before logging a
                no-ack warning (``0`` disables it). Default 30s.
            default_state: Initial siren state (``True`` = on, ``False`` = off)
                when the entity is first created.
            fixed_attributes: Static attributes sent with every update.
            entity_category: ``"config"`` or ``"diagnostic"`` grouping.
            disabled_by_default: Start disabled in HA.
            app_name: Override the app-name prefix used in the servent_id.
            creation_config: Advanced creation options.

        Returns:
            A :class:`ServEntSiren` wrapper with ``report(state=...)`` and typed
            state accessors (``get_state()``, ``is_on()``, ``is_off()``).

        """
        device_config, wait_for_creation, restore_state, previous_servent_ids = self._breakout_creation_config(
            creation_config,
        )

        entity_config = SirenConfig(
            servent_id=servent_id,
            name=name,
            available_tones=available_tones,
            supports_volume_set=supports_volume_set,
            supports_duration=supports_duration,
            optimistic=optimistic,
            default_state=default_state,
            fixed_attributes=fixed_attributes or {},
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
        )

        await self._create_entity(
            entity_config,
            device_config,
            wait_for_creation=wait_for_creation,
            restore_state=restore_state,
            previous_servent_ids=previous_servent_ids,
        )
        entity = ServEntSiren(
            self.__hass,
            entity_config.servent_id,
            entity_config,
            device_config,
            on_command,
            self._wrapper.logger,
            ack_timeout=ack_timeout,
        )
        self._register_command_listener(entity)
        self._register_entity(entity, creation_config)
        return entity

    def _register_command_listener(self, entity: ServEntControllableEntity[Any, Any]) -> None:
        """Wire the shared ``servent.entity_command`` event to the entity's handler.

        The component fires one shared event for every controllable-entity
        command; the listener filters by the (already app-prefixed)
        ``servent_id`` before dispatching. The listener is registered through
        the callbacks plugin so it is instrumented like any other callback
        and cleaned up on app termination / hot reload.
        """
        target_servent_id = entity.entity_config.servent_id

        async def command_callback(data: dict[str, Any]) -> None:
            if data.get("servent_id") != target_servent_id:
                return

            command_data = data.get("command")
            if not isinstance(command_data, dict):
                self._wrapper.logger.warning(
                    "Received a servent entity command without a valid `command` payload for `{servent_id}`: {data}",
                    servent_id=target_servent_id,
                    data=data,
                )
                return

            await entity._handle_command(command_data)  # noqa: SLF001

        entity.listener_id = self.__callbacks.listen_event(
            SERVENT_ENTITY_COMMAND_EVENT,
            command_callback,
        )

    _SERVENT_EXTENDED_BUTTON_PRESS_EVENT = "servent_extended_button_press"

    async def listen_button_press(
        self,
        callback: EventListenerCallback,
        button_name: str,
        event_name_to_fire: str,
        *,
        event_data: dict[str, Any] | None = None,
        device_class: ButtonDeviceClass | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        creation_config: ExtraConfig | None = None,
    ) -> ServEntButton:
        final_event = f"{self.__meta.get_app_name()}.{event_name_to_fire}"

        self._wrapper.logger.trace(
            "Creating Button with final_event name `{final_event}`. Length: {event_len}",
            final_event=final_event,
            event_len=len(final_event),
        )

        target_event = final_event
        target_event_data = event_data

        if len(final_event) > 50:
            self._wrapper.logger.trace(
                "Using Extended Button Press functionality for `{final_event}`",
                final_event=final_event,
            )
            target_event = self._SERVENT_EXTENDED_BUTTON_PRESS_EVENT
            target_event_data = {
                "true_event": final_event,
            }

        button = await self._create_button(
            servent_id=final_event,
            name=button_name,
            event=target_event,
            event_data=target_event_data or {},
            device_class=device_class,
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            creation_config=creation_config,
        )

        # Capture the listener id so callers can cancel it if needed.
        # We return it alongside the button object via a tuple but that would
        # change the public API; instead we store it on the button object for
        # introspection (apps can call servents.cancel_callback(button.listener_id)).
        if target_event == self._SERVENT_EXTENDED_BUTTON_PRESS_EVENT:
            self._wrapper.logger.trace(
                "Configuring Callback using Extended Button Press functionality for `{final_event}`",
                final_event=final_event,
            )

            # Pre-compute signature outside the callback so it isn't
            # redone on every button press.
            _cb_signature = inspect.signature(callback)
            _cb_valid_params = set(_cb_signature.parameters.keys())

            async def extended_callback(
                data: dict[str, Any],
            ) -> None:
                self._wrapper.logger.trace(
                    "Received Extended Button Press with event: `{final_event}`",
                    final_event=final_event,
                )
                # Guard against other producers firing this shared event
                # without the "true_event" key; use .get() instead of direct index.
                if data.get("true_event") != final_event:
                    # This event is not related to this button
                    return

                call_args = {}
                if "event_name" in _cb_valid_params:
                    call_args["event_name"] = event_name_to_fire
                if "data" in _cb_valid_params:
                    # Pass the actual fired event_data from `data`, not
                    # the registration-time closure value.
                    call_args["data"] = data.get("data") or event_data or {}

                callback_result = callback(**call_args)
                if callback_result is not None:
                    await callback_result

            listener_id = self.__callbacks.listen_event(
                f"servent.{target_event}",
                extended_callback,
            )

        else:
            self._wrapper.logger.trace(
                "Adding simple button press listener for {target_event}",
                target_event=target_event,
            )
            listener_id = self.__callbacks.listen_event(
                f"servent.{target_event}",
                callback,
            )

        # Store listener_id on button so it can be cancelled individually.
        button.listener_id = listener_id  # type: ignore[attr-defined]
        self._register_entity(button, creation_config)
        return button

    # -------------------------------------------------------------------------
    # Entity removal and orphan cleanup API
    # -------------------------------------------------------------------------

    def list_orphaned_servent_entities(self) -> list[dict[str, Any]]:
        """Return servent entities in the HA registry with no live owning app.

        Dry-run helper for cleanup — reports orphaned entities without removing anything.

        Compares the HA entity registry (all entities whose platform is
        ``servents``) against the state cache (which reflects what apps actually
        created and reported this session).  An entity is considered orphaned when
        it appears in the registry with ``platform="servents"`` but its
        ``servent_id`` attribute is NOT found in the state cache — meaning no
        running app has re-created/re-reported it since the last HA restart.

        The result is a list of dicts each containing:

        - ``entity_id``: the HA entity id string
        - ``servent_id``: the ``servent_id`` attribute stored in HA (may be
          ``None`` if the entity has no state-cache entry)
        - ``platform``: always ``"servents"``
        - ``unique_id``: the HA entity registry unique_id (may be ``None``)

        Requires Home Assistant to be configured; raises
        :class:`~domovoy.core.errors.DomovoyHassNotEnabledError` when it is not.
        This method is intentionally **non-destructive** and safe to call at any
        time — it only reads.
        """
        # Build the set of all servent_ids that currently exist in the HA state
        # cache.  These are entities whose owning app is active (it re-created the
        # entity in this session and the state is visible).  We scan every cached
        # entity and collect the "servent_id" attribute.
        live_servent_ids: set[str] = set()
        for entity_state in self.__hass.get_all_entities():
            sid = entity_state.attributes.get("servent_id")
            if sid is not None:
                live_servent_ids.add(str(sid))

        # Walk the HA entity registry looking for ServEnts-owned entities.
        # Anything not in live_servent_ids is an orphan.
        registry_entries = self.__hass.registry.all_entities()
        orphans: list[dict[str, Any]] = []

        for entry in registry_entries:
            if entry.platform != "servents":
                continue

            # Determine the servent_id for this registry entry.  The ServEnts
            # component's frozen registry unique_id is "sensor-<servent_id>".
            candidate_servent_id = _servent_id_from_registry_unique_id(entry.unique_id)

            # If the servent_id is live in the state cache, the entity has an
            # owning app and is NOT an orphan.
            if candidate_servent_id is not None and candidate_servent_id in live_servent_ids:
                continue

            orphans.append(
                {
                    "entity_id": str(entry.entity_id),
                    "servent_id": candidate_servent_id,
                    "platform": entry.platform,
                    "unique_id": entry.unique_id,
                },
            )

        return orphans

    async def cleanup_orphaned_devices(self, *, dry_run: bool = True) -> list[dict[str, Any]]:
        """Remove ServEnts devices that are no longer registered in this HA run.

        Wraps the existing ``servents.cleanup_devices``
        component service.  The component service drops every ServEnts *device*
        whose device_id was not re-created during the current HA session (i.e.
        devices whose owning app has been deleted or has not run yet).

        Args:
            dry_run: When ``True`` (the default), report what the cleanup would
                remove without calling the service.  When ``False``, calls
                ``servents.cleanup_devices`` and returns the same report.

        Returns:
            A list of dicts describing the orphaned entities found in the HA
            entity registry (servent platform entities with no live state).
            The list is the same whether ``dry_run`` is ``True`` or ``False``;
            the only difference is whether the actual service call is made.

        Each dict contains:

        - ``entity_id``: HA entity id string
        - ``servent_id``: the ``servent_id`` attribute (may be ``None``)
        - ``platform``: always ``"servents"``
        - ``unique_id``: HA entity registry unique_id (may be ``None``)

        Requires Home Assistant to be configured; raises
        :class:`~domovoy.core.errors.DomovoyHassNotEnabledError` when it is not.

        """
        # Show what would be removed BEFORE calling the destructive service.
        report = self.list_orphaned_servent_entities()

        if not dry_run:
            _logger.info(
                "cleanup_orphaned_devices: calling servents.cleanup_devices; "
                "{count} orphaned entities identified before cleanup",
                count=len(report),
            )
            await self.__hass.services.servents.cleanup_devices()

        return report

    async def remove_entity(
        self,
        servent_id: str,
        *,
        force: bool = False,
    ) -> None:
        """Remove a single servent entity by its servent_id.

        Requires component support for the ``servents.remove_entity`` service,
        which accepts ``{"servent_id": str}`` and removes exactly that entity
        from the HA entity registry plus the component's internal registrar.

        Args:
            servent_id: The (already-prefixed) servent_id to remove, e.g.
                ``"my_app-old_temp_sensor"``.  Pass the full prefixed id as
                stored in HA, not the short id used at creation time.
            force: When ``False`` (the default), raises
                :class:`~domovoy.plugins.servents.exceptions.ServentRemovalError`
                if the entity is currently tracked in this app's live inventory
                (i.e. it was created during this session and is presumably still
                in use).  Set ``force=True`` to remove it anyway.  Has no effect
                if the entity is not in this app's inventory (orphan removal).

        Raises:
            :class:`~domovoy.core.errors.DomovoyHassNotEnabledError`:
                Home Assistant is not configured.
            :class:`~domovoy.plugins.servents.exceptions.ServentNotFoundError`:
                The servent_id is not found in the HA entity registry (nothing to
                remove).
            :class:`~domovoy.plugins.servents.exceptions.ServentRemovalError`:
                The entity is actively owned by this app and ``force=False``.

        Component contract:
            ``servents.remove_entity`` — schema: ``{"servent_id": str}``

            Semantics: look up entity by servent_id; if not found, silently
            succeed (idempotent); remove entity from HA entity registry; remove
            device if no entities remain; remove definition from in-memory
            registrar.  Unknown servent_ids MUST NOT raise.  Registry removal
            errors propagate as ``HomeAssistantError``.

        """
        # Guard: HA must be enabled.  Calling any method that internally calls
        # _require_hass() will raise DomovoyHassNotEnabledError for us; using
        # registry.all_entities() is the lightest read that triggers this check.
        self.__hass.registry.all_entities()  # raises DomovoyHassNotEnabledError if HA disabled

        # Check if the servent_id is in THIS app's live inventory.
        owned = False if not hasattr(self, "_ServentsPlugin__entities") else servent_id in self.__entities

        if owned and not force:
            msg = (
                f"servent_id {servent_id!r} is actively owned by this app. "
                "Pass force=True to remove it anyway, or call it after the app "
                "has finished its initialization."
            )
            raise ServentRemovalError(msg)

        # Check that the entity actually exists in HA — either in the registry
        # (by unique_id match, which the component sets to sensor-<servent_id>)
        # or in the state cache (by servent_id attribute).
        expected_unique_ids = {
            _servent_registry_unique_id(servent_id),
            # Legacy tolerance for pre-contract tests/caches that exposed the
            # raw servent_id directly.
            servent_id,
        }
        found_in_registry = any(
            entry.platform == "servents" and entry.unique_id in expected_unique_ids
            for entry in self.__hass.registry.all_entities()
        )
        # The state-cache check catches entities that are live but may lack a
        # registry entry (e.g. fresh entities not yet persisted).
        found_in_state_cache = bool(
            self.__hass.get_entity_id_by_attribute("servent_id", servent_id),
        )

        if not found_in_registry and not found_in_state_cache:
            msg = (
                f"servent_id {servent_id!r} was not found in the HA entity registry "
                "or the state cache. Nothing to remove."
            )
            raise ServentNotFoundError(msg)

        try:
            remove_service = self.__hass.services.servents.remove_entity
        except AttributeError as exc:
            msg = (
                f"Cannot remove servent_id {servent_id!r}: the ServEnts component does "
                "not expose a 'servents.remove_entity' service. Update the ServEnts "
                "component to a version with removal support."
            )
            raise ServentRemovalError(msg) from exc

        result = remove_service(servent_id=servent_id)
        if inspect.isawaitable(result):
            await result

        if hasattr(self, "_ServentsPlugin__entities"):
            self.__entities.pop(servent_id, None)
