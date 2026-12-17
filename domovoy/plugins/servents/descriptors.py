"""Declarative entity definitions (class-level descriptors).

This module implements the *declarative* layer for ServEnts. Instead of writing
imperative ``create_*`` calls inside ``initialize()``, an app can declare its
entities as class attributes::

    class ClimateApp(AppBase[ClimateConfig]):
        target = ServEntNumberDef("target_temp", "Target Temperature",
                                  mode="slider", min_value=15, max_value=25)
        enabled = ServEntSwitchDef("enabled", "Enabled", default_state=True,
                                   on_change="on_enabled_changed")
        status = ServEntSensorDef("status", "Status")

        async def initialize(self) -> None:
            # all defs already created (concurrently) and bound onto the
            # instance as self.target / self.enabled / self.status before
            # initialize() runs.
            await self.status.set_to("idle")

Design notes
------------

- **Collection**: ``AppBaseWithoutConfig.__init_subclass__`` walks the class MRO
  and gathers every ``ServentEntityDef`` declared on the class or its bases into
  ``cls.__servent_defs__``. Subclasses inherit their parents' declarations, and a
  subclass redeclaring the same attribute name replaces the inherited one (MRO
  order: the most-derived declaration wins). We prefer ``__init_subclass__`` +
  descriptors over a metaclass because ``AppBase`` already carries ``Generic``
  machinery, and a custom metaclass risks a metaclass-conflict with user code.

- **Descriptor protocol**: each def implements ``__set_name__`` (to learn its
  own attribute name) and ``__get__`` / ``__set__``. Before the entity is
  created, ``__get__`` raises a clear error ("accessed before initialize()").
  After creation, the engine binds the created wrapper into the instance
  ``__dict__`` under a namespaced key, which ``__get__`` reads back so the
  attribute returns the live wrapper.

- **Pre-initialize concurrent creation**: the engine calls
  ``ServentsPlugin.create_declared_entities(app)`` *before* ``app.initialize()``.
  All declared entities are created concurrently with ``asyncio.gather`` and then
  bound onto the instance. A failure to create any declared entity aggregates
  into a ``ServentDeclarativeCreationError`` naming the failing descriptor, which
  propagates out of the initialize path and marks the app FAILED — matching the
  failure semantics of an exception raised inside ``initialize()``.

- **Callback resolution**: ``on_change`` may be given as a callable or as a
  string naming a method on the app instance. String / late-bound names are
  resolved against the *instance* at creation time (so bound methods work and
  the resolution happens after construction).

Only *input* entity types get descriptors here (sensor, binary_sensor, switch,
number, select, text, date, time, datetime). Controllable command/ack entities
(light, cover, fan, climate, lock, valve, siren) remain imperative: their
``on_command`` protocol and per-type command wrappers do not reduce cleanly to a
single late-bound name, and declarative descriptors only cover the input
types. Declare those in ``initialize()`` with the ``create_*`` escape hatch.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING, Any, cast

from .entities import OnChangeCallback

if TYPE_CHECKING:
    from servents.data_model.derived_consts import (
        BinarySensorDeviceClass,
        EntityCategory,
        NumberDeviceClass,
        NumberMode,
        SensorDeviceClass,
        SensorStateClass,
        SwitchDeviceClass,
    )

    from domovoy.applications import AppBaseWithoutConfig

    from . import ExtraConfig
    from .entities import ServEntEntity
    from .text import TextMode

# Sentinel stored on the instance when a declared entity has not been created
# yet. Distinguishes "not created" from "created and value is None".
_UNBOUND = object()


class ServentEntityDef:
    """Base class for declarative ServEnt entity descriptors.

    A descriptor stores the name of the ``ServentsPlugin.create_*`` method to
    call plus the positional and keyword arguments to pass. The framework
    collects every descriptor declared on an ``AppBase`` subclass, creates the
    corresponding entities concurrently before ``initialize()``, and binds the
    created wrapper onto the instance under the attribute name.
    """

    #: Name of the ``ServentsPlugin`` method that creates the entity.
    _create_method: str = ""

    def __init__(
        self,
        servent_id: str,
        name: str,
        *positional: Any,  # noqa: ANN401 - forwarded verbatim to create_* (mode/options)
        on_change: OnChangeCallback | str | None = None,
        **kwargs: Any,  # noqa: ANN401 - forwarded verbatim to create_*
    ) -> None:
        self.servent_id = servent_id
        self.entity_name = name
        self._positional = positional
        self._on_change = on_change
        self._kwargs = kwargs
        # Set by __set_name__ when the descriptor is assigned to a class
        # attribute. Used for error messages and as the instance __dict__ key.
        self.attr_name: str | None = None

    # -- descriptor protocol -------------------------------------------------

    def __set_name__(self, owner: type, name: str) -> None:
        self.attr_name = name

    def __get__(self, instance: Any, owner: type | None = None) -> Any:  # noqa: ANN401 - descriptor protocol
        if instance is None:
            # Accessed on the class itself (e.g. introspection) — return the def.
            return self
        # Read the bound wrapper stashed by the framework during pre-init creation.
        bound = instance.__dict__.get(self._instance_key(), _UNBOUND)
        if bound is _UNBOUND:
            msg = (
                f"Declarative servent entity '{self.attr_name or self.servent_id}' was accessed "
                "before it was created. Declared entities are created by the framework right "
                "before initialize() runs; do not read them in __init__ or at class scope."
            )
            raise ServentDescriptorNotCreatedError(msg)
        return bound

    def __set__(self, instance: Any, value: Any) -> None:  # noqa: ANN401 - descriptor protocol
        # Allow the framework (and user code, defensively) to rebind the created
        # wrapper onto the instance. Because this defines __set__, the descriptor
        # is a *data* descriptor and always wins over a plain instance attribute
        # of the same name for access — so we route the bound value through a
        # namespaced key that __get__ reads, keeping binding correct.
        instance.__dict__[self._instance_key()] = value

    def _instance_key(self) -> str:
        # Namespaced so the bound wrapper never collides with an unrelated
        # instance attribute of the same name.
        return f"__servent_bound__{self.attr_name or self.servent_id}"

    # -- creation ------------------------------------------------------------

    def _resolve_on_change(self, instance: object) -> OnChangeCallback | None:
        """Resolve the ``on_change`` argument against the app instance.

        Strings name a method / attribute on the instance; callables are used
        as-is. Resolution happens at creation time so bound methods work.
        """
        if self._on_change is None:
            return None
        if isinstance(self._on_change, str):
            resolved = getattr(instance, self._on_change, None)
            if resolved is None or not callable(resolved):
                msg = (
                    f"on_change for declarative entity "
                    f"'{self.attr_name or self.servent_id}' names '{self._on_change}', "
                    "which is not a callable attribute on the app instance."
                )
                raise ServentDeclarativeCallbackError(msg)
            return cast("OnChangeCallback", resolved)
        return self._on_change

    async def create(self, plugin: Any, instance: AppBaseWithoutConfig) -> ServEntEntity[Any]:  # noqa: ANN401 - plugin is ServentsPlugin (avoiding an import cycle)
        """Create the entity by delegating to the imperative ``create_*`` API.

        The declarative layer is pure sugar: every descriptor resolves to the
        corresponding ``ServentsPlugin.create_*`` call. No creation logic is
        duplicated here.
        """
        create_fn = getattr(plugin, self._create_method)
        kwargs = dict(self._kwargs)
        # Resolve a late-bound / named on_change callback if this create_*
        # supports it. Types that don't take on_change simply omit it.
        if self._supports_on_change():
            kwargs["on_change"] = self._resolve_on_change(instance)
        return await create_fn(self.servent_id, self.entity_name, *self._positional, **kwargs)

    def _supports_on_change(self) -> bool:
        # Sensor / binary_sensor are read-only from HA's side; they don't take
        # on_change. Everything else declared here does.
        return True

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.servent_id!r}, {self.entity_name!r})"


# ---------------------------------------------------------------------------
# Concrete descriptors — one per declarative input entity type
# ---------------------------------------------------------------------------


class ServEntSensorDef(ServentEntityDef):
    """Declarative :meth:`ServentsPlugin.create_sensor` (read-only, no on_change)."""

    _create_method = "create_sensor"

    def __init__(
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
    ) -> None:
        super().__init__(
            servent_id,
            name,
            default_state=default_state,
            fixed_attributes=fixed_attributes,
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            device_class=device_class,
            unit_of_measurement=unit_of_measurement,
            state_class=state_class,
            options=options,
            creation_config=creation_config,
        )

    def _supports_on_change(self) -> bool:
        return False


class ServEntBinarySensorDef(ServentEntityDef):
    """Declarative :meth:`ServentsPlugin.create_binary_sensor` (read-only)."""

    _create_method = "create_binary_sensor"

    def __init__(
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
    ) -> None:
        super().__init__(
            servent_id,
            name,
            default_state=default_state,
            fixed_attributes=fixed_attributes,
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            device_class=device_class,
            creation_config=creation_config,
        )

    def _supports_on_change(self) -> bool:
        return False


class ServEntSwitchDef(ServentEntityDef):
    """Declarative :meth:`ServentsPlugin.create_switch`."""

    _create_method = "create_switch"

    def __init__(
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
        on_change: OnChangeCallback | str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> None:
        super().__init__(
            servent_id,
            name,
            on_change=on_change,
            default_state=default_state,
            fixed_attributes=fixed_attributes,
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            device_class=device_class,
            creation_config=creation_config,
        )


class ServEntNumberDef(ServentEntityDef):
    """Declarative :meth:`ServentsPlugin.create_number`.

    ``mode`` is a required positional of ``create_number``; it is accepted here
    as a positional and forwarded positionally to the create call.
    """

    _create_method = "create_number"

    def __init__(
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
        on_change: OnChangeCallback | str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> None:
        super().__init__(
            servent_id,
            name,
            mode,  # forwarded positionally to create_number
            on_change=on_change,
            default_state=default_state,
            fixed_attributes=fixed_attributes,
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            device_class=device_class,
            unit_of_measurement=unit_of_measurement,
            min_value=min_value,
            max_value=max_value,
            step=step,
            creation_config=creation_config,
        )


class ServEntSelectDef(ServentEntityDef):
    """Declarative :meth:`ServentsPlugin.create_select`."""

    _create_method = "create_select"

    def __init__(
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
        on_change: OnChangeCallback | str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> None:
        super().__init__(
            servent_id,
            name,
            options,  # forwarded positionally to create_select
            on_change=on_change,
            default_state=default_state,
            fixed_attributes=fixed_attributes,
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            creation_config=creation_config,
        )


class ServEntTextDef(ServentEntityDef):
    """Declarative :meth:`ServentsPlugin.create_text`."""

    _create_method = "create_text"

    def __init__(
        self,
        servent_id: str,
        name: str,
        *,
        mode: TextMode | str | None = None,
        min_length: int | None = None,
        max_length: int | None = None,
        pattern: str | None = None,
        default_state: str | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        on_change: OnChangeCallback | str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> None:
        kwargs: dict[str, Any] = {
            "min_length": min_length,
            "max_length": max_length,
            "pattern": pattern,
            "default_state": default_state,
            "fixed_attributes": fixed_attributes,
            "entity_category": entity_category,
            "disabled_by_default": disabled_by_default,
            "app_name": app_name,
            "creation_config": creation_config,
        }
        # create_text has a non-None default for mode; only forward when set so
        # we don't override it with None.
        if mode is not None:
            kwargs["mode"] = mode
        super().__init__(servent_id, name, on_change=on_change, **kwargs)


class ServEntDateDef(ServentEntityDef):
    """Declarative :meth:`ServentsPlugin.create_date`."""

    _create_method = "create_date"

    def __init__(
        self,
        servent_id: str,
        name: str,
        *,
        default_state: datetime.date | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        on_change: OnChangeCallback | str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> None:
        super().__init__(
            servent_id,
            name,
            on_change=on_change,
            default_state=default_state,
            fixed_attributes=fixed_attributes,
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            creation_config=creation_config,
        )


class ServEntTimeDef(ServentEntityDef):
    """Declarative :meth:`ServentsPlugin.create_time`."""

    _create_method = "create_time"

    def __init__(
        self,
        servent_id: str,
        name: str,
        *,
        default_state: datetime.time | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        on_change: OnChangeCallback | str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> None:
        super().__init__(
            servent_id,
            name,
            on_change=on_change,
            default_state=default_state,
            fixed_attributes=fixed_attributes,
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            creation_config=creation_config,
        )


class ServEntDatetimeDef(ServentEntityDef):
    """Declarative :meth:`ServentsPlugin.create_datetime`."""

    _create_method = "create_datetime"

    def __init__(
        self,
        servent_id: str,
        name: str,
        *,
        default_state: datetime.datetime | None = None,
        fixed_attributes: dict[str, str | bool | float] | None = None,
        entity_category: EntityCategory | None = None,
        disabled_by_default: bool = False,
        app_name: str | None = None,
        on_change: OnChangeCallback | str | None = None,
        creation_config: ExtraConfig | None = None,
    ) -> None:
        super().__init__(
            servent_id,
            name,
            on_change=on_change,
            default_state=default_state,
            fixed_attributes=fixed_attributes,
            entity_category=entity_category,
            disabled_by_default=disabled_by_default,
            app_name=app_name,
            creation_config=creation_config,
        )


# ---------------------------------------------------------------------------
# Collection helper
# ---------------------------------------------------------------------------


def collect_servent_defs(cls: type) -> dict[str, ServentEntityDef]:
    """Collect declarative ServEnt descriptors declared on ``cls`` and its bases.

    Walks the MRO from the base-most class to the most-derived so that a
    subclass redeclaring an attribute name overrides the inherited descriptor
    (most-derived wins). If a subclass rebinds an inherited descriptor's name to
    a non-descriptor value, the inherited descriptor is dropped. Returns a
    mapping of attribute name -> descriptor.
    """
    collected: dict[str, ServentEntityDef] = {}
    # reversed(MRO): object first, the class itself last, so later assignments
    # (more derived) overwrite earlier ones for the same attribute name.
    for klass in reversed(cls.__mro__):
        for attr_name, value in vars(klass).items():
            if isinstance(value, ServentEntityDef):
                collected[attr_name] = value
            elif attr_name in collected:
                # A subclass redefined this attribute name to a non-descriptor
                # (plain value / method), shadowing the inherited def.
                del collected[attr_name]
    return collected


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ServentDescriptorNotCreatedError(RuntimeError):
    """Raised when a declarative entity is read before the framework created it."""


class ServentDeclarativeCallbackError(RuntimeError):
    """Raised when a named ``on_change`` cannot be resolved on the app instance."""


class ServentDeclarativeCreationError(RuntimeError):
    """Raised when one or more declared entities fail to be created.

    Names the failing descriptor(s) so the app-FAILED log points at the exact
    declaration. Wraps the first underlying error as ``__cause__``.
    """
