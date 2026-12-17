from __future__ import annotations

import asyncio
import datetime
import inspect
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal, TypeVar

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
from servents.data_model.entity_types import EntityType

from domovoy.core.errors import DomovoyError
from domovoy.core.logging.logger_adapter_with_trace import LoggerAdapterWithTrace
from domovoy.core.utils import parse_state
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.core import EntityState
from domovoy.plugins.hass.domains import (
    BinarySensorEntity,
    ButtonEntity,
    ClimateEntity,
    CoverEntity,
    DateEntity,
    DateTimeEntity,
    EventEntity,
    FanEntity,
    LightEntity,
    LockEntity,
    NumberEntity,
    SelectEntity,
    SensorEntity,
    SirenEntity,
    SwitchEntity,
    TextEntity,
    TimeEntity,
    ValveEntity,
)
from domovoy.plugins.hass.exceptions import HassApiInvalidValueError
from domovoy.plugins.hass.types import EntityID, HassData, HassValue, PrimitiveHassValue

from .controllable import (
    ClimateCommand,
    ClimateConfig,
    ControllableEntityType,
    CoverCommand,
    CoverConfig,
    FanCommand,
    FanConfig,
    LightCommand,
    LightConfig,
    LockCommand,
    LockConfig,
    ServentCommand,
    SirenCommand,
    SirenConfig,
    ValveCommand,
    ValveConfig,
)
from .datetime_entities import (
    DateConfig,
    DateEntityType,
    DatetimeConfig,
    DatetimeEntityType,
    TimeConfig,
    TimeEntityType,
)
from .event import EventConfig, EventEntityType
from .exceptions import ServentMissingRegistrationError
from .text import TextConfig, TextEntityType

if TYPE_CHECKING:
    from domovoy.plugins.callbacks import CallbacksPlugin

T = TypeVar("T", bound=EntityID)

# on_change callbacks receive (new, old) values already parsed to the entity's
# typed representation (bool for switch, float for number, str for select).
OnChangeCallback = Callable[[Any, Any], None | Awaitable[None]]

DEFAULT_COMMAND_ACK_TIMEOUT: float = 30.0


class ServEntEntity[T: EntityID]:
    def __init__(
        self,
        hass: HassPlugin,
        entity_type: EntityType | ControllableEntityType,
        servent_id: str,
        config: EntityConfig,
        device_config: DeviceConfig,
        entity_id_type: type[T],
    ) -> None:
        self.name = "ServEntEntity"
        self.__hass = hass
        self.type = entity_type
        self.id = servent_id
        self.entity_config = config
        self.device_config = device_config
        self.entity_id_type = entity_id_type
        self.__callbacks: CallbacksPlugin | None = None
        self._change_callback_ids: list[str] = []
        # Availability tracking. `_is_unavailable` reflects the last
        # availability we asked the component for; `auto_unavailable` controls
        # whether the engine's lifecycle hook may mark this entity unavailable
        # when the owning app enters FAILED/TERMINATED (opt-out per entity).
        self._is_unavailable: bool = False
        self.auto_unavailable: bool = True

    def cleanup(self) -> None:
        """Release any local (non-callback) resources held by this entity.

        Called by the engine when the owning app terminates or hot-reloads, in
        addition to the callback cancellation the callbacks machinery already
        performs. The base entity holds no such resources; controllable entities
        override this to cancel their pending no-ack timer so it does not fire
        (and retain the wrapper) after the app is gone.
        """

    async def set_to(
        self,
        state: HassValue,
        attributes: dict[str, object] | None = None,
        *,
        merge_attributes: bool = False,
    ) -> None:
        if attributes is not None and not isinstance(attributes, dict):
            raise DomovoyError("Attributes is not a dict")

        # Writing a state restores availability. We send an explicit
        # `available=True` so restore is unambiguous even for components that do
        # not infer availability from the presence of a state write. This is
        # what lets a restarted (hot-reloaded) app pull its entities back from
        # `unavailable` simply by re-reporting state in initialize().
        call_kwargs = {
            "servent_id": self.entity_config.servent_id,
            "state": state,  # type: ignore
            "attributes": attributes or {},  # type: ignore
            "available": True,
        }

        # Include merge flag if requested
        if merge_attributes:
            call_kwargs["merge_attributes"] = True  # type: ignore

        await self.__hass.services.servents.update_state(**call_kwargs)
        self._is_unavailable = False

    async def set_unavailable(self) -> None:
        """Mark this entity as ``unavailable`` in Home Assistant.

        Use this when the entity's upstream data source goes away (a probe
        times out, an external API is down, ...). The next :meth:`set_to` call
        restores availability automatically, or call :meth:`set_available` to
        clear the mark while keeping the last state. Idempotent.
        """
        await self.__hass.services.servents.update_state(
            servent_id=self.entity_config.servent_id,
            available=False,
        )
        self._is_unavailable = True

    async def set_available(self) -> None:
        """Mark this entity as available again without changing its state.

        :meth:`set_to` already restores availability as a side effect; use this
        when you want to clear an ``unavailable`` mark but keep the last state.
        """
        await self.__hass.services.servents.update_state(
            servent_id=self.entity_config.servent_id,
            available=True,
        )
        self._is_unavailable = False

    async def set_attributes(self, attributes: dict[str, object] | None) -> None:
        """Update this entity's attributes without changing its state.

        Use this when you need to refresh an attribute (like a forecast or
        sensor confidence) without re-recording the state change in HA's
        history. Attributes are sent as-is; to merge with existing attributes,
        use :meth:`set_to` with ``merge_attributes=True``.

        The entity's availability is not affected by this call.
        """
        if attributes is not None and not isinstance(attributes, dict):
            raise DomovoyError("Attributes must be a dict")

        # Omit 'state' and 'available' keys, sending only attributes.
        # This matches how set_unavailable/set_available work: the component
        # ignores missing keys and leaves the entity unchanged.
        await self.__hass.services.servents.update_state(
            servent_id=self.entity_config.servent_id,
            attributes=attributes or {},  # type: ignore
        )

    def is_unavailable(self) -> bool:
        """Return the last availability this wrapper asked the component for.

        This reflects Domovoy-side intent, not a live read of the HA state
        cache; it is ``True`` between a :meth:`set_unavailable` and the next
        :meth:`set_to` / :meth:`set_available`.
        """
        return self._is_unavailable

    def get_entity_id(self) -> T:
        entity_id = self.__hass.get_entity_id_by_attribute(
            "servent_id",
            self.entity_config.servent_id,
        )

        if entity_id:
            return self.entity_id_type(str(entity_id[0]))

        raise ServentMissingRegistrationError(
            "Servent Entity hasn't been registered in the system. Check if it has been disabled in HA",
        )

    def get_state(self) -> PrimitiveHassValue:
        return self.get_raw_state()

    def get_raw_state(self) -> PrimitiveHassValue:
        try:
            full_state = self.get_full_state()
            return full_state.state
        except ServentMissingRegistrationError:
            return "unknown"

    def get_state_attributes(self) -> HassData:
        full_state = self.get_full_state()
        return full_state.attributes

    def get_full_state(self) -> EntityState:
        entity_id: EntityID = self.get_entity_id()

        if entity_id:
            full_state = self.__hass.get_full_state(entity_id)

            if full_state is not None:
                return full_state

        raise ServentMissingRegistrationError(
            "The Servent Entity has not yet been registered in Home Assistant.",
        )

    def _set_callbacks_plugin(self, callbacks_plugin: CallbacksPlugin) -> None:
        """Inject the callbacks plugin for state listening.

        This is called by the servents plugin during entity creation to enable
        on_change callback registration.
        """
        self.__callbacks = callbacks_plugin

    def on_change(
        self,
        callback: OnChangeCallback,
        *,
        immediate: bool = False,
        oneshot: bool = False,
    ) -> str:
        """Register a callback for state changes on this entity.

        The callback receives ``(new, old)`` values parsed the same way this
        wrapper's ``get_state()`` parses them (e.g. ``"on"``/``"off"`` -> ``bool``
        for a switch). ``old`` is ``None`` when the previous state was unknown
        (e.g. the first change after entity creation).

        The listener is registered through the app's callbacks plugin, so it is
        automatically cancelled by the engine when the app terminates or
        hot-reloads — no manual cleanup is required.

        Args:
            callback: Async or sync function receiving (new, old) typed values.
            immediate: If True, fire the callback immediately with the current state.
            oneshot: If True, the callback fires only once.

        Returns:
            The callback ID (can be cancelled early via callbacks.cancel_callback).

        """
        if self.__callbacks is None:
            msg = (
                f"on_change cannot be used on {self.__class__.__name__}; "
                "callbacks plugin was not injected during entity creation"
            )
            raise DomovoyError(msg)

        entity_id = self.get_entity_id()

        # NOTE: declare only (old, new) parameters — listen_state introspects
        # the callback signature by parameter NAME and only passes parameters
        # whose names match ("entity_id", "attribute", "old", "new").
        async def typed_wrapper(old: HassValue, new: HassValue) -> None:
            # Parse old and new through the entity's typed get_state logic
            typed_new = self._parse_state_value(new)
            typed_old = self._parse_state_value(old) if old is not None else None

            result = callback(typed_new, typed_old)
            if inspect.isawaitable(result):
                await result

        # Register through the app's callbacks plugin. The resulting ids live
        # in the AppWrapper's event_callbacks registry, which the engine clears
        # via CallbackRegister.cancel_all_callbacks() on app termination.
        callback_ids = self.__callbacks.listen_state(
            entity_id,
            typed_wrapper,
            immediate=immediate,
            oneshot=oneshot,
        )

        # Track ids owned by this wrapper for early per-entity cancellation.
        self._change_callback_ids.extend(callback_ids)

        return callback_ids[0] if callback_ids else ""

    def cancel_on_change_callbacks(self) -> None:
        """Cancel all on_change listeners registered by this wrapper.

        This is an *early* cancellation helper for apps that want to stop
        listening before termination (e.g. when tearing down a feature at
        runtime). It is NOT required for normal app shutdown: on_change
        listeners are registered through the app's callbacks plugin, and the
        engine cancels every registered callback automatically when the app
        terminates or hot-reloads.
        """
        if self.__callbacks is None:
            return
        for callback_id in self._change_callback_ids:
            self.__callbacks.cancel_callback(callback_id)
        self._change_callback_ids.clear()

    def _parse_state_value(self, value: HassValue) -> object:
        """Parse a raw state value using the entity's get_state logic.

        Subclasses override this to provide typed parsing (e.g., "on" -> bool).
        The base implementation returns the value as-is.
        """
        if value is None or value == "unknown":
            return None
        return value


class ServEntSensor(ServEntEntity[SensorEntity]):
    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: SensorConfig,
        device_config: DeviceConfig,
    ) -> None:
        super().__init__(hass, EntityType.SENSOR, servent_id, config, device_config, SensorEntity)

    async def set_to(  # type: ignore
        self,
        state: float | str | datetime.datetime | None,
        attributes: dict | None = None,
        *,
        merge_attributes: bool = False,
    ) -> None:
        if isinstance(state, datetime.datetime):
            state = state.timestamp()

        return await super().set_to(state, attributes or {}, merge_attributes=merge_attributes)

    def get_state(self) -> float | int | str | datetime.datetime:  # type: ignore
        state = super().get_state()

        if isinstance(state, str):
            state = parse_state(state)

        elif not isinstance(state, float | int | str | datetime.datetime):
            msg = f"State of type `{type(state)}` is not valid for a ServentSensor Entity"
            raise HassApiInvalidValueError(msg)

        return state


class ServEntThresholdBinarySensor(ServEntEntity[BinarySensorEntity]):
    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: ThresholdBinarySensorConfig,
        device_config: DeviceConfig,
    ) -> None:
        super().__init__(
            hass,
            EntityType.THRESHOLD_BINARY_SENSOR,
            servent_id,
            config,
            device_config,
            BinarySensorEntity,
        )

    async def set_to(self, _state: bool, _attributes: dict | None = None) -> None:  # type: ignore # noqa: FBT001
        raise NotImplementedError("Threshold sensors cannot have their state set")

    def get_state(self) -> bool | None:  # type: ignore
        state = super().get_state()
        if state == "on":
            return True

        if state == "off":
            return False

        return None


class ServEntBinarySensor(ServEntEntity[BinarySensorEntity]):
    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: BinarySensorConfig,
        device_config: DeviceConfig,
    ) -> None:
        super().__init__(
            hass,
            EntityType.BINARY_SENSOR,
            servent_id,
            config,
            device_config,
            BinarySensorEntity,
        )

    async def set_on(self, attributes: dict | None = None) -> None:
        return await super().set_to(state=True, attributes=attributes)

    async def set_off(self, attributes: dict | None = None) -> None:
        return await super().set_to(state=False, attributes=attributes)

    async def set_to(  # type: ignore
        self,
        state: bool,  # noqa: FBT001
        attributes: dict | None = None,
        *,
        merge_attributes: bool = False,
    ) -> None:
        return await super().set_to(state=state, attributes=attributes, merge_attributes=merge_attributes)

    def get_state(self) -> bool | None:  # type: ignore
        state = super().get_state()
        if state == "on":
            return True

        if state == "off":
            return False

        return None

    def is_on(self) -> bool:
        return self.get_state() is True

    def is_off(self) -> bool:
        return self.get_state() is False


class ServEntSwitch(ServEntEntity[SwitchEntity]):
    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: SwitchConfig,
        device_config: DeviceConfig,
    ) -> None:
        super().__init__(hass, EntityType.SWITCH, servent_id, config, device_config, SwitchEntity)

    async def set_on(self, attributes: dict | None = None) -> None:
        return await super().set_to(state=True, attributes=attributes)

    async def set_off(self, attributes: dict | None = None) -> None:
        return await super().set_to(state=False, attributes=attributes)

    async def set_to(  # type: ignore
        self,
        state: bool,  # noqa: FBT001
        attributes: dict | None = None,
        *,
        merge_attributes: bool = False,
    ) -> None:
        return await super().set_to(state=state, attributes=attributes, merge_attributes=merge_attributes)

    def get_state(self) -> bool | None:  # type: ignore
        state = super().get_state()
        if state == "on":
            return True
        if state == "off":
            return False

        return None

    def is_on(self) -> bool:
        return self.get_state() is True

    def is_off(self) -> bool:
        return self.get_state() is False

    def _parse_state_value(self, value: HassValue) -> bool | None:  # type: ignore
        """Parse raw HA state ('on'/'off') to typed bool."""
        if value is None or value == "unknown":
            return None
        if value == "on":
            return True
        if value == "off":
            return False
        return None


class ServEntNumber(ServEntEntity[NumberEntity]):
    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: NumberConfig,
        device_config: DeviceConfig,
    ) -> None:
        super().__init__(hass, EntityType.NUMBER, servent_id, config, device_config, NumberEntity)

    async def set_to(  # type: ignore
        self,
        state: float,
        attributes: dict | None = None,
        *,
        merge_attributes: bool = False,
    ) -> None:
        return await super().set_to(state, attributes, merge_attributes=merge_attributes)

    def get_state(self) -> float | int | None:  # type: ignore
        state = super().get_state()

        if isinstance(state, str):
            state = parse_state(state)

        if not isinstance(state, float | int):
            return None

        return state

    def _parse_state_value(self, value: HassValue) -> float | int | None:  # type: ignore
        """Parse raw HA state to typed float/int."""
        if value is None or value == "unknown":
            return None

        if isinstance(value, str):
            value = parse_state(value)

        if isinstance(value, float | int):
            return value

        return None


class ServEntSelect(ServEntEntity[SelectEntity]):
    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: SelectConfig,
        device_config: DeviceConfig,
    ) -> None:
        super().__init__(hass, EntityType.SELECT, servent_id, config, device_config, SelectEntity)

    async def set_to(  # type: ignore
        self,
        state: str,
        attributes: dict[str, Any] | None = None,
        *,
        merge_attributes: bool = False,
    ) -> None:
        return await super().set_to(state, attributes, merge_attributes=merge_attributes)

    def _parse_state_value(self, value: HassValue) -> str | None:  # type: ignore
        """Parse raw HA state to typed str."""
        if value is None or value == "unknown":
            return None
        if isinstance(value, str):
            return value
        return None


class ServEntText(ServEntEntity[TextEntity]):
    """Wrapper for a Home Assistant ``text`` platform entity.

    Provides typed ``str`` access to a free-text input entity on the HA
    dashboard.  Supports the standard ``set_to(str)`` / ``get_state() -> str``
    interface plus ``on_change`` callbacks that receive typed ``(new, old)``
    string values.

    Length and pattern constraints declared in :class:`TextConfig` are
    validated client-side in :meth:`set_to` before the service call is made,
    giving immediate ``ValueError`` feedback rather than waiting for HA to
    reject the value.
    """

    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: TextConfig,
        device_config: DeviceConfig,
    ) -> None:
        super().__init__(
            hass,
            TextEntityType.TEXT,  # type: ignore[arg-type]
            servent_id,
            config,
            device_config,
            TextEntity,
        )
        self._text_config = config

    async def set_to(  # type: ignore[override]
        self,
        state: str,
        attributes: dict[str, Any] | None = None,
        *,
        merge_attributes: bool = False,
    ) -> None:
        """Set the text entity state, validating length and pattern first.

        Args:
            state: The new string value.
            attributes: Optional extra attributes to include in the update.
            merge_attributes: If True, merge attributes instead of replacing.

        Raises:
            ValueError: If ``state`` violates the ``min_length``,
                ``max_length``, or ``pattern`` constraints from the config.

        """
        if not isinstance(state, str):
            msg = f"ServEntText.set_to expects a str, got {type(state).__name__!r}"
            raise TypeError(msg)

        cfg = self._text_config

        if cfg.min_length is not None and len(state) < cfg.min_length:
            msg = f"Text value length {len(state)} is below minimum {cfg.min_length}"
            raise ValueError(msg)

        if cfg.max_length is not None and len(state) > cfg.max_length:
            msg = f"Text value length {len(state)} exceeds maximum {cfg.max_length}"
            raise ValueError(msg)

        if cfg.pattern is not None:
            import re  # noqa: PLC0415 — lazy import; only needed if pattern is set

            if not re.fullmatch(cfg.pattern, state):
                msg = f"Text value {state!r} does not match pattern {cfg.pattern!r}"
                raise ValueError(msg)

        return await super().set_to(state, attributes, merge_attributes=merge_attributes)

    def get_state(self) -> str | None:  # type: ignore[override]
        """Return the current text entity state as a typed ``str``."""
        state = super().get_state()
        if state is None or state == "unknown":
            return None
        if isinstance(state, str):
            return state
        return str(state)

    def _parse_state_value(self, value: HassValue) -> str | None:  # type: ignore[override]
        """Parse raw HA state to typed ``str`` for on_change callbacks."""
        if value is None or value == "unknown":
            return None
        if isinstance(value, str):
            return value
        return str(value)


class ServEntButton(ServEntEntity[ButtonEntity]):
    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: ButtonConfig,
        device_config: DeviceConfig,
    ) -> None:
        super().__init__(hass, EntityType.BUTTON, servent_id, config, device_config, ButtonEntity)


class ServEntControllableEntity[T: EntityID, TCommand: ServentCommand](ServEntEntity[T]):
    """Base for command/ack entities (light, cover, fan; later climate, lock, valve, siren).

    Command flow:

    1. HA calls a native service (``light.turn_on`` etc.) on the servent entity.
    2. The component fires ``servent.entity_command`` with the partial intent.
    3. The plugin-registered listener parses the command dataclass and calls
       :meth:`_handle_command`, which starts the no-ack timer and invokes the
       app's ``on_command`` callback.
    4. The app performs the physical action and calls :meth:`report`, which
       acks the command (cancelling the timer) and echoes actual state to HA.

    If the app never reports within ``ack_timeout`` seconds a warning is
    logged; HA state stays at the last reported value (unless the entity is
    ``optimistic``, in which case the component already applied the commanded
    state and no ack is expected). Exceptions from ``on_command`` are handled
    by the standard callback instrumentation and leave entity state untouched.
    """

    def __init__(
        self,
        hass: HassPlugin,
        entity_type: ControllableEntityType,
        servent_id: str,
        config: EntityConfig,
        device_config: DeviceConfig,
        entity_id_type: type[T],
        command_type: type[TCommand],
        on_command: Any,  # noqa: ANN401 - flexible-signature callback, validated at call time
        logger: LoggerAdapterWithTrace[Any],
        *,
        optimistic: bool,
        ack_timeout: float,
    ) -> None:
        super().__init__(hass, entity_type, servent_id, config, device_config, entity_id_type)
        self._command_type = command_type
        self._on_command = on_command
        self._logger = logger
        self._optimistic = optimistic
        self._ack_timeout = ack_timeout
        self._pending_ack_handle: asyncio.TimerHandle | None = None
        self.listener_id: str | None = None

    async def _handle_command(self, command_data: dict[str, Any]) -> None:
        """Parse the raw command payload and dispatch to the app callback.

        Called by the plugin's ``servent.entity_command`` listener (already
        filtered by ``servent_id`` and instrumented, so exceptions here are
        logged without crashing the app and never mutate entity state).
        """
        command = self._command_type.from_event_data(command_data)

        if command.is_empty():
            self._logger.warning(
                "Received empty command for servent entity `{servent_id}`. Ignoring.",
                servent_id=self.entity_config.servent_id,
            )
            return

        self._start_ack_timer()

        try:
            result = self._on_command(command)
            if inspect.isawaitable(result):
                await result
        except BaseException:
            # The failure is logged by the standard callback instrumentation;
            # cancel the pending no-ack warning so it isn't redundant noise.
            # Entity state stays untouched (report() was never called).
            self._cancel_ack_timer()
            raise

    def _start_ack_timer(self) -> None:
        if self._optimistic or self._ack_timeout <= 0:
            return

        self._cancel_ack_timer()

        servent_id = self.entity_config.servent_id
        timeout = self._ack_timeout

        def _warn_no_ack() -> None:
            self._pending_ack_handle = None
            self._logger.warning(
                "Servent entity `{servent_id}` received a command but the app did not call "
                "report() within {timeout}s. Home Assistant will keep showing the last "
                "reported state.",
                servent_id=servent_id,
                timeout=timeout,
            )

        self._pending_ack_handle = asyncio.get_running_loop().call_later(timeout, _warn_no_ack)

    def _cancel_ack_timer(self) -> None:
        if self._pending_ack_handle is not None:
            self._pending_ack_handle.cancel()
            self._pending_ack_handle = None

    def cleanup(self) -> None:
        # Cancel a pending no-ack warning so it cannot fire (and hold the wrapper
        # alive) after the owning app has terminated / hot-reloaded.
        self._cancel_ack_timer()

    async def _report_native_state(
        self,
        native_state: dict[str, Any],
        attributes: dict[str, Any] | None,
    ) -> None:
        """Send actual device state to HA, acking any pending command.

        ``native_state`` holds only the fields being reported (``None`` values
        already stripped); unmentioned fields keep their current value in HA.
        This serves both command acks and out-of-band physical-state updates.
        """
        self._cancel_ack_timer()
        await super().set_to(native_state, attributes)

    async def set_to(  # type: ignore[override]
        self,
        state: HassValue,
        attributes: dict[str, object] | None = None,
        *,
        merge_attributes: bool = False,
    ) -> None:
        raise NotImplementedError(
            "Controllable servent entities do not support set_to(). Use report() instead.",
        )


class ServEntLight(ServEntControllableEntity[LightEntity, LightCommand]):
    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: LightConfig,
        device_config: DeviceConfig,
        on_command: Any,  # noqa: ANN401
        logger: LoggerAdapterWithTrace[Any],
        *,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
    ) -> None:
        super().__init__(
            hass,
            ControllableEntityType.LIGHT,
            servent_id,
            config,
            device_config,
            LightEntity,
            LightCommand,
            on_command,
            logger,
            optimistic=config.optimistic,
            ack_timeout=ack_timeout,
        )

    async def report(
        self,
        *,
        state: bool | None = None,
        brightness: int | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        native_state: dict[str, Any] = {}
        if state is not None:
            native_state["state"] = state
        if brightness is not None:
            native_state["brightness"] = brightness

        await self._report_native_state(native_state, attributes)

    def get_state(self) -> bool | None:  # type: ignore
        state = super().get_state()
        if state == "on":
            return True
        if state == "off":
            return False
        return None

    def is_on(self) -> bool:
        return self.get_state() is True

    def is_off(self) -> bool:
        return self.get_state() is False


class ServEntCover(ServEntControllableEntity[CoverEntity, CoverCommand]):
    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: CoverConfig,
        device_config: DeviceConfig,
        on_command: Any,  # noqa: ANN401
        logger: LoggerAdapterWithTrace[Any],
        *,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
    ) -> None:
        super().__init__(
            hass,
            ControllableEntityType.COVER,
            servent_id,
            config,
            device_config,
            CoverEntity,
            CoverCommand,
            on_command,
            logger,
            optimistic=config.optimistic,
            ack_timeout=ack_timeout,
        )

    async def report(
        self,
        *,
        state: Literal["open", "opening", "closing", "closed"] | None = None,
        position: int | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        native_state: dict[str, Any] = {}
        if state is not None:
            native_state["state"] = state
        if position is not None:
            native_state["position"] = position

        await self._report_native_state(native_state, attributes)

    def get_state(self) -> Literal["open", "opening", "closing", "closed"] | None:  # type: ignore
        state = super().get_state()
        if state in ("open", "opening", "closing", "closed"):
            return state  # type: ignore[return-value]
        return None


class ServEntFan(ServEntControllableEntity[FanEntity, FanCommand]):
    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: FanConfig,
        device_config: DeviceConfig,
        on_command: Any,  # noqa: ANN401
        logger: LoggerAdapterWithTrace[Any],
        *,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
    ) -> None:
        super().__init__(
            hass,
            ControllableEntityType.FAN,
            servent_id,
            config,
            device_config,
            FanEntity,
            FanCommand,
            on_command,
            logger,
            optimistic=config.optimistic,
            ack_timeout=ack_timeout,
        )

    async def report(
        self,
        *,
        state: bool | None = None,
        percentage: int | None = None,
        preset_mode: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        native_state: dict[str, Any] = {}
        if state is not None:
            native_state["state"] = state
        if percentage is not None:
            native_state["percentage"] = percentage
        if preset_mode is not None:
            native_state["preset_mode"] = preset_mode

        await self._report_native_state(native_state, attributes)

    def get_state(self) -> bool | None:  # type: ignore
        state = super().get_state()
        if state == "on":
            return True
        if state == "off":
            return False
        return None

    def is_on(self) -> bool:
        return self.get_state() is True

    def is_off(self) -> bool:
        return self.get_state() is False


class ServEntClimate(ServEntControllableEntity[ClimateEntity, ClimateCommand]):
    """Controllable ``climate`` / thermostat servent entity.

    Climate is the richest controllable platform. Its state is
    **multi-dimensional**:

    - The HA *state* is the ``hvac_mode`` (``off`` / ``heat`` / ``cool`` /
      ``heat_cool`` / ``auto`` / ``dry`` / ``fan_only``).
    - Everything else is an *attribute*: the commanded setpoints
      (``target_temperature`` or the ``target_temp_low`` / ``target_temp_high``
      range), the selected ``fan_mode`` / ``preset_mode`` / ``swing_mode``, the
      measured ``current_temperature`` / ``current_humidity`` (out-of-band
      physical readings), and the derived ``hvac_action`` (``heating`` /
      ``cooling`` / ``idle`` / ``off`` — what the device is *actually* doing).

    :meth:`report` reflects that split: ``hvac_mode`` becomes the servent state
    while the remaining keyword arguments become HA attributes. As with every
    controllable, only the arguments you pass are sent — ``None`` fields are
    omitted and left unchanged, so ``report()`` serves both command acks and
    out-of-band sensor updates (a plain
    ``await thermostat.report(current_temperature=19.5)`` from a temperature
    listener is fully supported).
    """

    _CLIMATE_ATTR_FIELDS = (
        "target_temperature",
        "target_temp_high",
        "target_temp_low",
        "current_temperature",
        "current_humidity",
        "fan_mode",
        "preset_mode",
        "swing_mode",
        "hvac_action",
    )

    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: ClimateConfig,
        device_config: DeviceConfig,
        on_command: Any,  # noqa: ANN401
        logger: LoggerAdapterWithTrace[Any],
        *,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
    ) -> None:
        super().__init__(
            hass,
            ControllableEntityType.CLIMATE,
            servent_id,
            config,
            device_config,
            ClimateEntity,
            ClimateCommand,
            on_command,
            logger,
            optimistic=config.optimistic,
            ack_timeout=ack_timeout,
        )

    async def report(
        self,
        *,
        hvac_mode: str | None = None,
        target_temperature: float | None = None,
        target_temp_high: float | None = None,
        target_temp_low: float | None = None,
        current_temperature: float | None = None,
        current_humidity: float | None = None,
        fan_mode: str | None = None,
        preset_mode: str | None = None,
        swing_mode: str | None = None,
        hvac_action: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        """Echo actual thermostat state to HA (command ack or out-of-band update).

        ``hvac_mode`` maps to the HA *state*; every other keyword maps to a HA
        *attribute*. Only the arguments you pass are sent; ``None`` fields are
        omitted and left unchanged in HA. ``attributes`` supplies any extra
        custom attributes.

        Args:
            hvac_mode: The active HVAC mode (becomes the entity state).
            target_temperature: Single-setpoint target (single-target mode).
            target_temp_high: Upper setpoint (range mode).
            target_temp_low: Lower setpoint (range mode).
            current_temperature: Measured temperature (out-of-band reading).
            current_humidity: Measured humidity (out-of-band reading).
            fan_mode: Selected fan mode.
            preset_mode: Selected preset.
            swing_mode: Selected swing mode.
            hvac_action: What the device is actually doing (``heating`` /
                ``cooling`` / ``idle`` / ``off``).
            attributes: Extra custom attributes to merge into the update.

        """
        # hvac_mode is the servent STATE (multi-dimensional split: state vs
        # attributes). A dict payload holds only the fields present, mirroring
        # the command/ack update_state dict contract; None fields are omitted so the
        # component leaves them unchanged.
        candidate_fields: dict[str, Any] = {
            "hvac_mode": hvac_mode,
            "target_temperature": target_temperature,
            "target_temp_high": target_temp_high,
            "target_temp_low": target_temp_low,
            "current_temperature": current_temperature,
            "current_humidity": current_humidity,
            "fan_mode": fan_mode,
            "preset_mode": preset_mode,
            "swing_mode": swing_mode,
            "hvac_action": hvac_action,
        }
        native_state: dict[str, Any] = {key: value for key, value in candidate_fields.items() if value is not None}

        await self._report_native_state(native_state, attributes)

    def get_state(self) -> str | None:  # type: ignore[override]
        """Return the current ``hvac_mode`` (the HA state) as a typed ``str``."""
        state = super().get_state()
        if state is None or state == "unknown":
            return None
        if isinstance(state, str):
            return state
        return str(state)

    def get_hvac_mode(self) -> str | None:
        """Alias for :meth:`get_state` — the HA state is the hvac mode."""
        return self.get_state()

    def get_current_temperature(self) -> float | None:
        """Return the last reported ``current_temperature`` attribute, if any."""
        return self._get_float_attribute("current_temperature")

    def get_target_temperature(self) -> float | None:
        """Return the last reported ``target_temperature`` attribute, if any."""
        return self._get_float_attribute("target_temperature")

    def _get_float_attribute(self, name: str) -> float | None:
        try:
            attributes = self.get_state_attributes()
        except ServentMissingRegistrationError:
            return None
        value = attributes.get(name)
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                return None
        return None

    def _parse_state_value(self, value: HassValue) -> str | None:  # type: ignore[override]
        """Parse raw HA state (the hvac_mode) to a typed ``str`` for on_change."""
        if value is None or value == "unknown":
            return None
        if isinstance(value, str):
            return value
        return str(value)


# ---------------------------------------------------------------------------
# Long-tail controllable entities — lock, valve, siren
# ---------------------------------------------------------------------------


class ServEntLock(ServEntControllableEntity[LockEntity, LockCommand]):
    """Controllable ``lock`` servent entity.

    Presents a lock or gate in Home Assistant. The HA UI renders a
    lock/unlock control (and optionally an open button). The ``on_command``
    callback receives a :class:`LockCommand` with the requested ``action``
    (``"lock"`` / ``"unlock"`` / ``"open"``) and the user-supplied ``code``
    string (``None`` when not applicable). After performing the physical
    action, call :meth:`report` to echo the actual state.

    ``report()`` accepts the HA lock states:
    ``"locked"`` / ``"locking"`` / ``"unlocking"`` / ``"unlocked"`` /
    ``"jammed"`` / ``"opening"`` / ``"open"``.
    """

    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: LockConfig,
        device_config: DeviceConfig,
        on_command: Any,  # noqa: ANN401
        logger: LoggerAdapterWithTrace[Any],
        *,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
    ) -> None:
        super().__init__(
            hass,
            ControllableEntityType.LOCK,
            servent_id,
            config,
            device_config,
            LockEntity,
            LockCommand,
            on_command,
            logger,
            optimistic=config.optimistic,
            ack_timeout=ack_timeout,
        )

    async def report(
        self,
        *,
        state: Literal["locked", "locking", "unlocking", "unlocked", "jammed", "opening", "open"] | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        """Echo actual lock state to HA (command ack or out-of-band update).

        Args:
            state: The actual lock state. ``None`` leaves the current state
                unchanged in HA (useful for attribute-only updates).
            attributes: Extra custom attributes to merge into the update.

        """
        native_state: dict[str, Any] = {}
        if state is not None:
            native_state["state"] = state

        await self._report_native_state(native_state, attributes)

    def get_state(  # type: ignore[override]
        self,
    ) -> Literal["locked", "locking", "unlocking", "unlocked", "jammed", "opening", "open"] | None:
        """Return the current lock state as a typed string."""
        state = super().get_state()
        if state in ("locked", "locking", "unlocking", "unlocked", "jammed", "opening", "open"):
            return state  # type: ignore[return-value]
        return None

    def is_locked(self) -> bool:
        """Return ``True`` when the lock is in the ``"locked"`` state."""
        return self.get_state() == "locked"

    def is_unlocked(self) -> bool:
        """Return ``True`` when the lock is in the ``"unlocked"`` state."""
        return self.get_state() == "unlocked"


class ServEntValve(ServEntControllableEntity[ValveEntity, ValveCommand]):
    """Controllable ``valve`` servent entity.

    Valves share HA's cover protocol (open/close/stop/set_position) but are
    rendered as fluid controllers on the dashboard and treated accordingly by
    HomeKit. The ``on_command`` callback receives a :class:`ValveCommand` with
    the requested ``action`` (``"open"`` / ``"close"`` / ``"stop"``) and an
    optional ``position`` (0-100, when ``supports_position=True``). After
    performing the physical action, call :meth:`report` to echo the actual
    state.

    ``report()`` accepts the HA valve states:
    ``"opening"`` / ``"open"`` / ``"closing"`` / ``"closed"``.
    """

    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: ValveConfig,
        device_config: DeviceConfig,
        on_command: Any,  # noqa: ANN401
        logger: LoggerAdapterWithTrace[Any],
        *,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
    ) -> None:
        super().__init__(
            hass,
            ControllableEntityType.VALVE,
            servent_id,
            config,
            device_config,
            ValveEntity,
            ValveCommand,
            on_command,
            logger,
            optimistic=config.optimistic,
            ack_timeout=ack_timeout,
        )

    async def report(
        self,
        *,
        state: Literal["opening", "open", "closing", "closed"] | None = None,
        position: int | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        """Echo actual valve state to HA (command ack or out-of-band update).

        Args:
            state: The actual valve state. ``None`` leaves the current state
                unchanged in HA.
            position: Current position 0-100 (requires ``supports_position``).
            attributes: Extra custom attributes to merge into the update.

        """
        native_state: dict[str, Any] = {}
        if state is not None:
            native_state["state"] = state
        if position is not None:
            native_state["position"] = position

        await self._report_native_state(native_state, attributes)

    def get_state(self) -> Literal["opening", "open", "closing", "closed"] | None:  # type: ignore[override]
        """Return the current valve state as a typed string."""
        state = super().get_state()
        if state in ("opening", "open", "closing", "closed"):
            return state  # type: ignore[return-value]
        return None


class ServEntSiren(ServEntControllableEntity[SirenEntity, SirenCommand]):
    """Controllable ``siren`` servent entity.

    Sirens are binary on/off devices. When the siren is turned on, HA may pass
    optional parameters: a ``tone`` (from ``SirenConfig.available_tones``), a
    ``volume_level`` (0-100, when ``supports_volume_set=True``), and a
    ``duration`` in seconds (when ``supports_duration=True``). These arrive on
    :class:`SirenCommand` alongside the ``state`` bool.

    :meth:`report` sends the on/off state back to HA. Siren state is a
    ``bool`` in HA (``True`` = on, ``False`` = off).
    """

    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: SirenConfig,
        device_config: DeviceConfig,
        on_command: Any,  # noqa: ANN401
        logger: LoggerAdapterWithTrace[Any],
        *,
        ack_timeout: float = DEFAULT_COMMAND_ACK_TIMEOUT,
    ) -> None:
        super().__init__(
            hass,
            ControllableEntityType.SIREN,
            servent_id,
            config,
            device_config,
            SirenEntity,
            SirenCommand,
            on_command,
            logger,
            optimistic=config.optimistic,
            ack_timeout=ack_timeout,
        )

    async def report(
        self,
        *,
        state: bool | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        """Echo actual siren state to HA (command ack or out-of-band update).

        Args:
            state: ``True`` = siren on, ``False`` = siren off. ``None`` leaves
                the current state unchanged in HA.
            attributes: Extra custom attributes to merge into the update.

        """
        native_state: dict[str, Any] = {}
        if state is not None:
            native_state["state"] = state

        await self._report_native_state(native_state, attributes)

    def get_state(self) -> bool | None:  # type: ignore[override]
        """Return the current siren state as a typed ``bool``."""
        state = super().get_state()
        if state == "on" or state is True:
            return True
        if state == "off" or state is False:
            return False
        return None

    def is_on(self) -> bool:
        """Return ``True`` when the siren is active."""
        return self.get_state() is True

    def is_off(self) -> bool:
        """Return ``True`` when the siren is off."""
        return self.get_state() is False


# ---------------------------------------------------------------------------
# Date / Time / Datetime input entities
# ---------------------------------------------------------------------------


class ServEntDate(ServEntEntity[DateEntity]):
    """Wrapper for a Home Assistant ``date`` platform entity.

    Provides typed ``datetime.date`` access to a date-picker input on the HA
    dashboard.  Supports ``set_to(datetime.date)`` / ``get_state() ->
    datetime.date | None`` plus ``on_change`` callbacks that receive typed
    ``(new, old)`` ``datetime.date`` values.

    Wire format: state is sent and received as ISO-8601 date strings
    (``"YYYY-MM-DD"``).
    """

    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: DateConfig,
        device_config: DeviceConfig,
    ) -> None:
        super().__init__(
            hass,
            DateEntityType.DATE,  # type: ignore[arg-type]
            servent_id,
            config,
            device_config,
            DateEntity,
        )

    async def set_to(  # type: ignore[override]
        self,
        state: datetime.date,
        attributes: dict[str, Any] | None = None,
        *,
        merge_attributes: bool = False,
    ) -> None:
        """Set the date entity state.

        Args:
            state: The new date value.  A ``datetime.date`` is serialised to
                ``"YYYY-MM-DD"`` before the service call.
            attributes: Optional extra attributes to include in the update.
            merge_attributes: If True, merge attributes instead of replacing.

        Raises:
            TypeError: If ``state`` is not a ``datetime.date`` (or is a
                ``datetime.datetime``, which is a subclass of ``date`` and
                would silently lose time-of-day information).

        """
        if not isinstance(state, datetime.date) or isinstance(state, datetime.datetime):
            msg = f"ServEntDate.set_to expects a datetime.date (not datetime), got {type(state).__name__!r}"
            raise TypeError(msg)

        date_str = state.isoformat()
        return await super().set_to(date_str, attributes, merge_attributes=merge_attributes)

    def get_state(self) -> datetime.date | None:  # type: ignore[override]
        """Return the current date entity state as a typed ``datetime.date``."""
        state = super().get_state()
        if state is None or state == "unknown":
            return None
        if isinstance(state, datetime.datetime):
            return state.date()
        if isinstance(state, datetime.date):
            return state
        if isinstance(state, str):
            try:
                return datetime.date.fromisoformat(state)
            except ValueError:
                return None
        return None

    def _parse_state_value(self, value: HassValue) -> datetime.date | None:  # type: ignore[override]
        """Parse raw HA state to typed ``datetime.date`` for on_change callbacks."""
        if value is None or value == "unknown":
            return None
        if isinstance(value, datetime.datetime):
            return value.date()
        if isinstance(value, datetime.date):
            return value
        if isinstance(value, str):
            try:
                return datetime.date.fromisoformat(value)
            except ValueError:
                return None
        return None


class ServEntTime(ServEntEntity[TimeEntity]):
    """Wrapper for a Home Assistant ``time`` platform entity.

    Provides typed ``datetime.time`` access to a time-picker input on the HA
    dashboard.  Supports ``set_to(datetime.time)`` / ``get_state() ->
    datetime.time | None`` plus ``on_change`` callbacks that receive typed
    ``(new, old)`` ``datetime.time`` values.

    Wire format: state is sent and received as ``"HH:MM:SS"`` strings.
    """

    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: TimeConfig,
        device_config: DeviceConfig,
    ) -> None:
        super().__init__(
            hass,
            TimeEntityType.TIME,  # type: ignore[arg-type]
            servent_id,
            config,
            device_config,
            TimeEntity,
        )

    async def set_to(  # type: ignore[override]
        self,
        state: datetime.time,
        attributes: dict[str, Any] | None = None,
        *,
        merge_attributes: bool = False,
    ) -> None:
        """Set the time entity state.

        Args:
            state: The new time value.  A ``datetime.time`` is serialised to
                ``"HH:MM:SS"`` (timezone info stripped because HA ``time``
                entities are always local/naive).
            attributes: Optional extra attributes to include in the update.
            merge_attributes: If True, merge attributes instead of replacing.

        Raises:
            TypeError: If ``state`` is not a ``datetime.time``.

        """
        if not isinstance(state, datetime.time):
            msg = f"ServEntTime.set_to expects a datetime.time, got {type(state).__name__!r}"
            raise TypeError(msg)

        # Strip timezone info — HA ``time`` entities are always local/naive.
        time_str = state.replace(tzinfo=None).isoformat()
        return await super().set_to(time_str, attributes, merge_attributes=merge_attributes)

    def get_state(self) -> datetime.time | None:  # type: ignore[override]
        """Return the current time entity state as a typed ``datetime.time``."""
        state = super().get_state()
        if state is None or state == "unknown":
            return None
        if isinstance(state, datetime.time):
            return state
        if isinstance(state, str):
            try:
                return datetime.time.fromisoformat(state)
            except ValueError:
                return None
        return None

    def _parse_state_value(self, value: HassValue) -> datetime.time | None:  # type: ignore[override]
        """Parse raw HA state to typed ``datetime.time`` for on_change callbacks."""
        if value is None or value == "unknown":
            return None
        if isinstance(value, datetime.time):
            return value
        if isinstance(value, str):
            try:
                return datetime.time.fromisoformat(value)
            except ValueError:
                return None
        return None


class ServEntDatetime(ServEntEntity[DateTimeEntity]):
    """Wrapper for a Home Assistant ``date_time`` platform entity.

    Provides typed ``datetime.datetime`` access to a datetime-picker input on
    the HA dashboard.  Supports ``set_to(datetime.datetime)`` /
    ``get_state() -> datetime.datetime | None`` plus ``on_change`` callbacks
    that receive typed ``(new, old)`` timezone-aware ``datetime.datetime``
    values.

    Timezone handling:
        - ``set_to()`` accepts both tz-aware and naive datetimes.  Naive
          values are localised to the app's configured timezone (from
          ``meta.get_config_tz()``, injected at creation time via
          :meth:`set_tz`).  Tz-aware values are used as-is.
        - ``get_state()`` always returns a tz-aware ``datetime.datetime``
          (the component stores and returns UTC-offset strings).

    Wire format: state is sent as ISO-8601 with offset
    (``"YYYY-MM-DDTHH:MM:SS+HH:MM"``); received values are auto-parsed by the
    HA WebSocket parser to tz-aware ``datetime.datetime`` objects.
    """

    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: DatetimeConfig,
        device_config: DeviceConfig,
        tz: datetime.tzinfo | None = None,
    ) -> None:
        super().__init__(
            hass,
            DatetimeEntityType.DATETIME,  # type: ignore[arg-type]
            servent_id,
            config,
            device_config,
            DateTimeEntity,
        )
        self._tz = tz

    def set_tz(self, tz: datetime.tzinfo) -> None:
        """Inject the configured timezone for naive-datetime localisation.

        Called by ``create_datetime`` immediately after construction, using the
        timezone from ``meta.get_config_tz()``.
        """
        self._tz = tz

    def _localise(self, dt: datetime.datetime) -> datetime.datetime:
        """Localise a naive datetime to the app timezone; return tz-aware as-is."""
        if dt.tzinfo is not None:
            return dt
        tz = self._tz
        if tz is None:
            # Fall back to UTC if no timezone was injected.
            return dt.replace(tzinfo=datetime.UTC)
        return dt.replace(tzinfo=tz)

    async def set_to(  # type: ignore[override]
        self,
        state: datetime.datetime,
        attributes: dict[str, Any] | None = None,
        *,
        merge_attributes: bool = False,
    ) -> None:
        """Set the datetime entity state.

        Args:
            state: The new datetime value.  Naive datetimes are localised to
                the app's configured timezone before serialisation.  The value
                is serialised to ISO-8601 with timezone offset.
            attributes: Optional extra attributes to include in the update.
            merge_attributes: If True, merge attributes instead of replacing.

        Raises:
            TypeError: If ``state`` is not a ``datetime.datetime``.

        """
        if not isinstance(state, datetime.datetime):
            msg = f"ServEntDatetime.set_to expects a datetime.datetime, got {type(state).__name__!r}"
            raise TypeError(msg)

        aware = self._localise(state)
        dt_str = aware.isoformat()
        return await super().set_to(dt_str, attributes, merge_attributes=merge_attributes)

    def _parse_to_aware_datetime(self, value: object) -> datetime.datetime | None:
        """Convert a raw HA state value to a tz-aware ``datetime.datetime``.

        Shared by :meth:`get_state` and :meth:`_parse_state_value` to keep
        return-statement counts inside ruff's PLR0911 limit.
        """
        if value is None or value == "unknown":
            return None
        if isinstance(value, datetime.datetime):
            return value if value.tzinfo is not None else self._localise(value)
        if isinstance(value, str):
            try:
                dt = datetime.datetime.fromisoformat(value)
                return dt if dt.tzinfo is not None else self._localise(dt)
            except ValueError:
                pass
        return None

    def get_state(self) -> datetime.datetime | None:  # type: ignore[override]
        """Return the current datetime entity state as a tz-aware ``datetime.datetime``."""
        return self._parse_to_aware_datetime(super().get_state())

    def _parse_state_value(self, value: HassValue) -> datetime.datetime | None:  # type: ignore[override]
        """Parse raw HA state to tz-aware ``datetime.datetime`` for on_change callbacks."""
        return self._parse_to_aware_datetime(value)


# ---------------------------------------------------------------------------
# Event entities (stateless triggers with UI history)
# ---------------------------------------------------------------------------


class ServEntEvent(ServEntEntity[EventEntity]):
    """Wrapper for a Home Assistant ``event`` platform entity.

    Event entities are **stateless triggers**: the HA state is the ISO-8601
    timestamp of the most recent trigger; the ``event_type`` and any custom
    attributes travel as HA *attributes*.  Unlike binary sensors there is no
    "state to flip back"; each :meth:`trigger` call advances the entity's
    timestamp and appends a record to the HA history — ideal for doorbells,
    button presses, power-pattern detections, and any other occurrence that
    should appear in the dashboard without a lingering on/off state.

    The wrapper calls the component's ``servents.trigger_event`` service
    rather than the usual ``servents.update_state``, because the HA
    ``event`` platform advances its internal timestamp via
    ``async_trigger_event`` — a dedicated internal call that the component
    must route through the normal HA trigger path.

    ``trigger()`` validates ``event_type`` against the ``event_types`` list
    declared at creation time.  An invalid event type raises :class:`ValueError`
    immediately (client-side), before any service call is made.

    Availability inherits from :class:`ServEntEntity` — ``set_unavailable()``,
    ``set_available()``, and ``auto_unavailable`` all work identically.

    Wire format (``servents.trigger_event`` service payload):

    .. code-block:: json

        {
          "servent_id": "<app_name>-<servent_id>",
          "event_type": "pressed",
          "attributes": { "confidence": 0.93 }
        }
    """

    def __init__(
        self,
        hass: HassPlugin,
        servent_id: str,
        config: EventConfig,
        device_config: DeviceConfig,
    ) -> None:
        super().__init__(
            hass,
            EventEntityType.EVENT,  # type: ignore[arg-type]
            servent_id,
            config,
            device_config,
            EventEntity,
        )
        self._event_config = config

    async def trigger(
        self,
        event_type: str,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        """Fire the event entity, advancing its HA timestamp and recording history.

        Args:
            event_type: The event type to fire.  Must be one of the
                ``event_types`` declared at entity creation time; raises
                :class:`ValueError` otherwise.
            attributes: Optional extra attributes included with the event
                (e.g. ``{"confidence": 0.93}``).  These are attached to the
                HA *attribute* dict alongside the mandatory
                ``event_type`` attribute the component injects.

        Raises:
            ValueError: ``event_type`` is not in the allowed list.

        """
        allowed = self._event_config.event_types
        if event_type not in allowed:
            msg = (
                f"ServEntEvent.trigger: event_type {event_type!r} is not in "
                f"the allowed list {allowed!r} for servent_id "
                f"{self._event_config.servent_id!r}"
            )
            raise ValueError(msg)

        # Call the dedicated component trigger service. The component routes
        # this to `async_trigger_event` on the HA event entity, which:
        #   1. Sets the entity state to the current ISO-8601 timestamp.
        #   2. Attaches event_type (and any extra attributes) to the entity
        #      attribute dict so automations can filter on them.
        #   3. Appends an entry to the HA recorder history.
        await self._ServEntEntity__hass.services.servents.trigger_event(  # type: ignore[attr-defined]
            servent_id=self._event_config.servent_id,
            event_type=event_type,
            attributes=attributes or {},
        )

    async def set_to(self, state: HassValue, attributes: dict[str, object] | None = None) -> None:  # type: ignore[override]
        """Not supported for event entities.

        Event entities are stateless; use :meth:`trigger` instead.

        Raises:
            NotImplementedError: Always.

        """
        raise NotImplementedError(
            "Event entities do not support set_to(). Use trigger(event_type, attributes=) instead.",
        )

    def get_state(self) -> str | None:  # type: ignore[override]
        """Return the ISO-8601 timestamp of the most recent trigger, or ``None``.

        The HA ``event`` platform sets the entity state to the timestamp of
        the last :meth:`trigger` call; before the first trigger the state is
        ``None`` / ``"unknown"``.
        """
        state = super().get_state()
        if state is None or state == "unknown":
            return None
        if isinstance(state, str):
            return state
        return str(state)

    def _parse_state_value(self, value: HassValue) -> str | None:  # type: ignore[override]
        """Parse raw HA state (an ISO-8601 timestamp) for on_change callbacks."""
        if value is None or value == "unknown":
            return None
        if isinstance(value, str):
            return value
        return str(value)
