from __future__ import annotations

import asyncio
import datetime
import fnmatch
import inspect
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Concatenate, ParamSpec

from domovoy_typing.services import HassSyntheticDomainsServiceCalls

from domovoy.applications.types import Interval, Retry
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.context import context_logger
from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.core.logging import get_logger
from domovoy.core.utils import get_callback_name
from domovoy.plugins import callbacks
from domovoy.plugins.hass.domains import (
    get_type_instance_for_entity_id,
)
from domovoy.plugins.hass.exceptions import HassUnknownEntityError
from domovoy.plugins.plugins import AppPlugin

from .calendar import CalendarEvent
from .config import HaCoreConfig
from .conversation import ConversationResult
from .core import EntityState, HassCore
from .entity_group import EntityGroup
from .exceptions import HassApiCommandError, HassConfirmationError, HassHistoryError
from .history import HistoricalState, StatisticMetadata, StatRow
from .media import MediaHelper
from .notify import MobileNotifier
from .presence import PresenceHelper
from .registry import Area, Device, Floor, Label, RegistryHelper
from .scenes import SceneSnapshot
from .scenes import snapshot as _snapshot_impl
from .todo import TodoItem
from .triggers import DeviceTriggerInfo, TriggerBuilder
from .types import EntityID, HassData, HassValue, PrimitiveHassValue
from .updates import (
    HassSupervisorNotAvailableError as HassSupervisorNotAvailableError,
)
from .updates import (
    SupervisorHelper,
    UpdatesHelper,
)
from .updates import (
    UpdateInfo as UpdateInfo,
)

P = ParamSpec("P")

_missing_entities_logger = get_logger("missing_entitites")


@dataclass
class ServiceDetails:
    has_response: bool


class HassPlugin(AppPlugin):
    __hass: HassCore | None
    _wrapper: AppWrapper
    __callbacks: callbacks.CallbacksPlugin
    __cached_service_definitions: dict[str, ServiceDetails] | None = None
    presence: PresenceHelper
    registry: RegistryHelper
    updates: UpdatesHelper
    supervisor: SupervisorHelper
    media: MediaHelper

    def __init__(
        self,
        name: str,
        wrapper: AppWrapper,
        hass_core: HassCore | None,
    ) -> None:
        super().__init__(name, wrapper)
        self.__hass = hass_core
        self.presence = PresenceHelper(self)
        # Registry access. Always instantiated; every method raises
        # DomovoyHassNotEnabledError when HA is not configured.
        self.registry = RegistryHelper(hass_core)
        # Update and supervisor awareness. Always instantiated;
        # every method raises DomovoyHassNotEnabledError when HA is not configured.
        self.updates = UpdatesHelper(hass_core)
        self.supervisor = SupervisorHelper(hass_core)
        # Media player and TTS helpers. Always instantiated; every
        # method raises DomovoyHassNotEnabledError when HA is not configured.
        self.media = MediaHelper(self)
        if hass_core is not None:
            self.services: HassSyntheticDomainsServiceCalls = HassSyntheticDomainsServiceCalls(self)

    def __getattr__(self, name: str) -> object:
        # Accessing .services (or any other missing instance attribute)
        # when HA is disabled must raise DomovoyHassNotEnabledError, not
        # AttributeError. __getattr__ is only called when normal lookup fails.
        if name == "services":
            raise DomovoyHassNotEnabledError
        raise AttributeError(name)

    def is_enabled(self) -> bool:
        return self.__hass is not None

    def _require_hass(self) -> HassCore:
        if self.__hass is None:
            raise DomovoyHassNotEnabledError
        return self.__hass

    def prepare(self) -> None:
        super().prepare()
        self.__callbacks = self._wrapper.get_pluginx(callbacks.CallbacksPlugin)
        self.presence.register_callbacks_plugin(self.__callbacks)

    def get_full_state(self, entity_id: EntityID) -> EntityState:
        """Get the complete state object for a Home Assistant entity.

        Args:
            entity_id: The EntityID to retrieve state for. Can also accept string for backwards compatibility.

        Returns:
            EntityState object containing state, attributes, last_changed, and last_updated.

        Raises:
            HassUnknownEntityError: If the entity does not exist in the state cache.

        """
        if isinstance(entity_id, str):
            entity_id = get_type_instance_for_entity_id(entity_id)

        entity_state = self._require_hass().get_state(entity_id)

        if entity_state is None:
            raise HassUnknownEntityError(entity_id)

        return entity_state

    def warn_if_entity_doesnt_exists(self, entity_id: EntityID | Sequence[EntityID] | None) -> None:
        """Log a warning if the specified entity or entities don't exist in the Home Assistant cache.

        Useful for debugging typos in entity IDs during development.

        Args:
            entity_id: Single EntityID, sequence of EntityIDs, or None. If None, no action is taken.

        """
        if entity_id is None:
            return

        hass_core = self.__hass
        if hass_core is None:
            return

        entity_id = wrap_entity_id_as_list(entity_id)

        for eid in entity_id:
            if not hass_core.entity_exists_in_cache(eid):
                _missing_entities_logger.warning(
                    "[{app_name}] '{entity_id}' doesn't exist in Hass.",
                    entity_id=eid,
                    app_name=self._wrapper.get_app_name_for_logs(),
                )

    def get_entity_id_by_attribute(
        self,
        attribute: str,
        value: str | None,
    ) -> list[EntityID]:
        """Find all entities that have a specific attribute with the given value.

        Args:
            attribute: The name of the attribute to search for.
            value: The value to match. If None, returns entities that have the attribute regardless of value.

        Returns:
            List of EntityIDs that match the criteria.

        """
        return self._require_hass().get_entity_id_by_attribute(attribute, value)

    def get_all_entities(self) -> list[EntityState]:
        """Get the complete state objects for all entities in the Home Assistant cache.

        Returns:
            List of EntityState objects for every entity known to Home Assistant.

        """
        return self._require_hass().get_all_entities()

    def get_all_entity_ids(self) -> frozenset[EntityID]:
        """Get all entity IDs currently in the Home Assistant cache.

        Returns:
            Frozen set of EntityID objects representing all known entities.

        """
        return self._require_hass().get_all_entity_ids()

    async def fire_event(
        self,
        event_type: str,
        event_data: HassData | None = None,
    ) -> None:
        """Fire a custom event on the Home Assistant event bus.

        Args:
            event_type: The type/name of the event to fire.
            event_data: Optional dictionary of data to include with the event.

        """
        await self._require_hass().fire_event(event_type, event_data)

    async def get_service_definitions(self) -> HassData:
        """Retrieve service definitions from Home Assistant.

        Returns:
            Dictionary containing all available services and their schemas.

        """
        return await self._require_hass().get_service_definitions()

    async def listen_trigger(
        self,
        trigger: HassData | TriggerBuilder,
        callback: Callable[Concatenate[HassData, P], None | Awaitable[None]],
        oneshot: bool = False,  # noqa: FBT001, FBT002
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str:
        """Subscribe to a Home Assistant trigger configuration.

        Triggers are HA's automation system primitives (state, numeric_state, time, etc.).

        Accepts either a raw ``HassData`` dict or a typed trigger builder from
        ``domovoy.plugins.hass.triggers`` (e.g. ``StateTrigger``,
        ``NumericStateTrigger``).  Builders are coerced to a dict via
        ``trigger.to_hass_dict()`` before being sent to HA.

        Args:
            trigger: Trigger configuration -- either a plain dict or a typed
                builder such as ``StateTrigger``, ``NumericStateTrigger``,
                ``TimeTrigger``, ``TimePatternTrigger``, ``SunTrigger``,
                ``ZoneTrigger``, ``TemplateTrigger``, ``MqttTrigger``,
                ``EventTrigger``, or ``DeviceTrigger``.
            callback: Function to call when trigger fires. Receives trigger variables as first argument.
            oneshot: If True, unsubscribe after the first trigger event.
            *callback_args: Additional positional arguments to pass to callback.
            **callback_kwargs: Additional keyword arguments to pass to callback.

        Returns:
            Subscription ID string that can be used to cancel the trigger subscription.

        """
        context_logger.set(self._wrapper.logger)

        trigger_dict: HassData = trigger.to_hass_dict() if isinstance(trigger, TriggerBuilder) else trigger

        hass_core = self._require_hass()
        instrumented_callback = self._wrapper.instrument_app_callback(callback)

        # Use get_callback_name so plain functions/lambdas don't raise
        # AttributeError on __self__; compute once outside the closure.
        _callback_name = get_callback_name(callback)

        @self._wrapper.handle_exception_and_logging(callback)
        async def listen_trigger_callback(
            subscription_id: int,
            trigger_vars: HassData,
        ) -> None:
            self._wrapper.logger.trace(
                "Calling Listen Trigger Callback: {callback_name} from callback_id: {subscription_id}",
                callback_name=_callback_name,
                subscription_id=subscription_id,
            )

            # Invoke the user callback first so a disconnect during
            # unsubscribe doesn't swallow the one allowed firing.
            await instrumented_callback(
                subscription_id,
                trigger_vars,
                *callback_args,
                **callback_kwargs,
            )

            if oneshot:
                await hass_core.unsubscribe_trigger(subscription_id)

        return str(
            await hass_core.subscribe_trigger(
                listen_trigger_callback,
                trigger_dict,
            ),
        )

    def __extract_and_validate_area_id(
        self,
        service_name: str,
        raw: object,
    ) -> str | list[str] | None:
        """Coerce an area_id kwarg (str id, Area object, or list of either) to str ids.

        Warns when a name/id is not found in the registry snapshot.
        """
        if raw is None:
            return None

        def _resolve_one(value: object) -> str:
            if isinstance(value, Area):
                return value.id
            area_str = str(value)
            # Validate against the registry snapshot (warn-only, like entity validation).
            known = self.__hass.get_registry_areas() if self.__hass is not None else {}  # type: ignore[union-attr]
            if known and area_str not in known:
                # Try by name/alias (case-insensitive) using the registry helper
                match = self.registry.area(area_str) if self.__hass is not None else None
                if match is None:
                    _missing_entities_logger.warning(
                        "[{app_name}] area '{area_id}' not found in HA registry (service: {service_name})",
                        app_name=self._wrapper.get_app_name_for_logs(),
                        area_id=area_str,
                        service_name=service_name,
                    )
                else:
                    return match.id
            return area_str

        if isinstance(raw, list):
            return [_resolve_one(item) for item in raw]
        return _resolve_one(raw)

    def __extract_and_validate_floor_id(
        self,
        service_name: str,
        raw: object,
    ) -> str | list[str] | None:
        """Coerce a floor_id kwarg (str id, Floor object, or list of either) to str ids."""
        if raw is None:
            return None

        def _resolve_one(value: object) -> str:
            if isinstance(value, Floor):
                return value.id
            floor_str = str(value)
            known = self.__hass.get_registry_floors() if self.__hass is not None else {}  # type: ignore[union-attr]
            if known and floor_str not in known:
                match = self.registry.floor(floor_str) if self.__hass is not None else None
                if match is None:
                    _missing_entities_logger.warning(
                        "[{app_name}] floor '{floor_id}' not found in HA registry (service: {service_name})",
                        app_name=self._wrapper.get_app_name_for_logs(),
                        floor_id=floor_str,
                        service_name=service_name,
                    )
                else:
                    return match.id
            return floor_str

        if isinstance(raw, list):
            return [_resolve_one(item) for item in raw]
        return _resolve_one(raw)

    def __extract_and_validate_device_id(
        self,
        service_name: str,
        raw: object,
    ) -> str | list[str] | None:
        """Coerce a device_id kwarg (str id, Device object, or list of either) to str ids."""
        if raw is None:
            return None

        def _resolve_one(value: object) -> str:
            if isinstance(value, Device):
                return value.id
            device_str = str(value)
            known = self.__hass.get_registry_devices() if self.__hass is not None else {}  # type: ignore[union-attr]
            if known and device_str not in known:
                _missing_entities_logger.warning(
                    "[{app_name}] device '{device_id}' not found in HA registry (service: {service_name})",
                    app_name=self._wrapper.get_app_name_for_logs(),
                    device_id=device_str,
                    service_name=service_name,
                )
            return device_str

        if isinstance(raw, list):
            return [_resolve_one(item) for item in raw]
        return _resolve_one(raw)

    def __extract_and_validate_label_id(
        self,
        service_name: str,
        raw: object,
    ) -> str | list[str] | None:
        """Coerce a label_id kwarg (str id, Label object, or list of either) to str ids."""
        if raw is None:
            return None

        def _resolve_one(value: object) -> str:
            if isinstance(value, Label):
                return value.id
            label_str = str(value)
            known = self.__hass.get_registry_labels() if self.__hass is not None else {}  # type: ignore[union-attr]
            if known and label_str not in known:
                match = self.registry.label(label_str) if self.__hass is not None else None
                if match is None:
                    _missing_entities_logger.warning(
                        "[{app_name}] label '{label_id}' not found in HA registry (service: {service_name})",
                        app_name=self._wrapper.get_app_name_for_logs(),
                        label_id=label_str,
                        service_name=service_name,
                    )
                else:
                    return match.id
            return label_str

        if isinstance(raw, list):
            return [_resolve_one(item) for item in raw]
        return _resolve_one(raw)

    async def render_template(
        self,
        template: str,
        variables: HassData | None = None,
    ) -> HassData:
        """Render a Jinja2 template using Home Assistant.

        One-shot template render. Subscribes, takes the first result, and unsubscribes.

        Args:
            template: The Jinja2 template string to render (e.g. "{{ states('sensor.x') | float }}").
            variables: Optional dict of variables to pass to the template.

        Returns:
            The rendered result value (typically a string, number, bool, or dict).

        Raises:
            DomovoyHassNotEnabledError: If Home Assistant is not configured.

        Example:
            ```python
            value = await self.hass.render_template("{{ states('sensor.outdoor_temp') | float }}")
            count = await self.hass.render_template(
                "{{ expand('group.all_lights') | selectattr('state','eq','on') | list | count }}"
            )
            ```

        """
        context_logger.set(self._wrapper.logger)
        hass_core = self._require_hass()

        result = await hass_core.render_template(template, variables)
        self._wrapper.logger.trace(
            "Rendered template: {template} with result: {result}",
            template=template,
            result=result,
        )
        return result

    async def listen_template(
        self,
        template: str,
        callback: Callable[Concatenate[HassData, P], None | Awaitable[None]],
        variables: HassData | None = None,
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str:
        """Subscribe to template re-renders when dependencies change.

        The callback fires each time the template result changes. This is a persistent
        subscription routed through the normal callbacks machinery (cleanup inherited).

        Args:
            template: The Jinja2 template string to render.
            callback: Async function to call on each re-render. Receives the template
                     result value as first argument.
            variables: Optional dict of variables to pass to the template.
            *callback_args: Additional positional arguments to pass to callback.
            **callback_kwargs: Additional keyword arguments to pass to callback.

        Returns:
            Subscription ID string that can be used to cancel the subscription.

        Raises:
            DomovoyHassNotEnabledError: If Home Assistant is not configured.

        Example:
            ```python
            async def on_light_count(count):
                self.log.info("Lights on: {count}", count=count)

            await self.hass.listen_template(
                "{{ expand('group.all_lights') | selectattr('state','eq','on') | list | count }}",
                on_light_count
            )
            ```

        """
        context_logger.set(self._wrapper.logger)

        hass_core = self._require_hass()
        instrumented_callback = self._wrapper.instrument_app_callback(callback)

        _callback_name = get_callback_name(callback)

        @self._wrapper.handle_exception_and_logging(callback)
        async def listen_template_callback(
            subscription_id: int,
            event_data: HassData,
        ) -> None:
            self._wrapper.logger.trace(
                "Calling Listen Template Callback: {callback_name} from callback_id: {subscription_id}",
                callback_name=_callback_name,
                subscription_id=subscription_id,
            )

            # Extract the result value from the event data
            result_value = event_data.get("result")  # HA sends result in the event

            await instrumented_callback(
                subscription_id,
                result_value,  # type: ignore[arg-type]
                *callback_args,
                **callback_kwargs,
            )

        return str(
            await hass_core.subscribe_render_template(
                listen_template_callback,
                template,
                variables,
            ),
        )

    async def call_service(  # noqa: PLR0911
        self,
        service_name: str,
        *,
        return_response: bool = False,
        throw_on_error: bool = False,
        retry: Retry | None = None,
        **kwargs: HassValue,
    ) -> HassData | None:
        """Call a Home Assistant service.

        Prefer using the typed service stubs (self.services.domain.service_name) over this method.

        Args:
            service_name: Service to call in format "domain.service" (e.g., "light.turn_on").
            return_response: If True, wait for and return the service response data.
            throw_on_error: If True, raise exceptions on errors. If False, log errors without raising.
            retry: Optional Retry policy for retrying transient service call failures.
            **kwargs: Service data parameters. entity_id can be EntityID or list[EntityID].
                area_id, floor_id, device_id, label_id expand HA targets server-side.
                area_id / floor_id / label_id also accept Area / Floor / Label registry objects.
                device_id also accepts a Device registry object.

        Returns:
            Service response data if return_response is True and service returns data, otherwise None.

        Raises:
            HassApiCommandError: If throw_on_error is True and service call fails, or after retry exhaustion.

        """
        service_name_segments = service_name.split(".")

        if len(service_name_segments) != 2:
            self._wrapper.logger.error(
                "Cannot call service {service_name}. Invalid service name",
                service_name=service_name,
            )
            return None

        domain = service_name_segments[0]
        service = service_name_segments[1]

        entity_id: EntityID | list[EntityID] | None = None
        if "entity_id" in kwargs and ("domovoy_drop_target" not in kwargs or not kwargs["domovoy_drop_target"]):
            # We add the ignore because there is no easy way
            # to restrict the typing of kwargs until python 3.12
            entity_id = kwargs["entity_id"]  # type: ignore

            if (
                entity_id is None
                or (isinstance(entity_id, list) and not all(isinstance(sub, EntityID) for sub in entity_id))
                or (not isinstance(entity_id, EntityID) and not isinstance(entity_id, list))
            ):
                self._wrapper.logger.error(
                    "Cannot call service `{service_name}`. The `entity_id` key has an invalid type."
                    " Only `EntityID` or `list[EntityID]` are allowed. If passing a list, make sure "
                    "all the elements are EntityID. {entity_id}",
                    service_name=service_name,
                    entity_id=entity_id,
                )
                return None

            kwargs.pop("entity_id")

        if "domovoy_drop_target" in kwargs:
            kwargs.pop("domovoy_drop_target")

        if "service_data_entity_id" in kwargs:
            # The field may be a single EntityID/str or a list.
            # Previously str() was applied unconditionally, turning a list like
            # ["light.a", "light.b"] into a garbage single entity-id string.
            raw_eid = kwargs.pop("service_data_entity_id")
            if isinstance(raw_eid, list):
                coerced: EntityID | list[EntityID] = [get_type_instance_for_entity_id(str(item)) for item in raw_eid]
            else:
                coerced = get_type_instance_for_entity_id(str(raw_eid))
            self.warn_if_entity_doesnt_exists(coerced or None)
            kwargs["entity_id"] = coerced  # type: ignore

        self.warn_if_entity_doesnt_exists(entity_id)

        # Extract and validate non-entity service target kwargs.
        # These are pulled out of kwargs (not passed to HA as service_data) and
        # forwarded as target selectors.  Area/floor/label names are resolved to
        # ids via the registry; Device/Area/Floor/Label objects are accepted as
        # well as plain strings.  Unknown ids/names produce a warning, not an
        # error, matching the warn_if_entity_doesnt_exists pattern.
        raw_area_id = kwargs.pop("area_id", None)  # type: ignore[assignment]
        raw_floor_id = kwargs.pop("floor_id", None)  # type: ignore[assignment]
        raw_device_id = kwargs.pop("device_id", None)  # type: ignore[assignment]
        raw_label_id = kwargs.pop("label_id", None)  # type: ignore[assignment]

        resolved_area_id: str | list[str] | None = None
        resolved_floor_id: str | list[str] | None = None
        resolved_device_id: str | list[str] | None = None
        resolved_label_id: str | list[str] | None = None

        if raw_area_id is not None:
            resolved_area_id = self.__extract_and_validate_area_id(service_name, raw_area_id)
        if raw_floor_id is not None:
            resolved_floor_id = self.__extract_and_validate_floor_id(service_name, raw_floor_id)
        if raw_device_id is not None:
            resolved_device_id = self.__extract_and_validate_device_id(service_name, raw_device_id)
        if raw_label_id is not None:
            resolved_label_id = self.__extract_and_validate_label_id(service_name, raw_label_id)

        hass_core = self._require_hass()

        # Apply retry logic if policy is provided
        retry_policy = retry if retry is not None else Retry()
        max_attempts = retry_policy.get_attempts()

        last_exception: HassApiCommandError | None = None

        for attempt_index in range(max_attempts):
            try:
                # Wait before the attempt if this is a retry
                if attempt_index > 0:
                    wait_seconds = retry_policy.backoff_seconds_for_attempt(attempt_index)
                    if wait_seconds > 0:
                        await asyncio.sleep(wait_seconds)

                return await hass_core.call_service(
                    domain=domain,
                    service=service,
                    service_data=kwargs,
                    entity_id=entity_id,
                    area_id=resolved_area_id,
                    floor_id=resolved_floor_id,
                    device_id=resolved_device_id,
                    label_id=resolved_label_id,
                    return_response=return_response,
                )
            except HassApiCommandError as e:
                last_exception = e

                # Always raise if we're initializing
                if self._wrapper.status == AppStatus.INITIALIZING:
                    raise

                # Match on substring so minor HA rewording doesn't silently
                # stop the retry; wrap the retry itself so it cannot raise even when
                # throw_on_error=False, honouring the documented no-throw contract.
                if "caller did not ask for responses" in e.message:
                    try:
                        return await hass_core.call_service(
                            domain=domain,
                            service=service,
                            service_data=kwargs,
                            entity_id=entity_id,
                            area_id=resolved_area_id,
                            floor_id=resolved_floor_id,
                            device_id=resolved_device_id,
                            label_id=resolved_label_id,
                            return_response=True,
                        )
                    except HassApiCommandError as retry_e:
                        last_exception = retry_e
                        if throw_on_error:
                            raise
                        self._wrapper.logger.error(
                            "There was an error when retrying the command with return_response=True. "
                            "Exception was not raised to app. Message: {exception_message}",
                            exception_message=str(retry_e),
                        )
                        return None

                # If this is the last attempt and throw_on_error is True, raise
                if attempt_index == max_attempts - 1 and throw_on_error:
                    raise

                # If this is the last attempt and throw_on_error is False, log and return None
                if attempt_index == max_attempts - 1:
                    self._wrapper.logger.error(
                        "Service call failed after {attempts} attempts. "
                        "Exception was not raised to app. Message: {exception_message}",
                        attempts=max_attempts,
                        exception_message=str(e),
                    )
                    return None

                # Continue to next retry attempt
                continue

        # Should not reach here, but handle it gracefully
        if last_exception:
            if throw_on_error:
                raise last_exception
            self._wrapper.logger.error(
                "Service call failed. Exception was not raised to app. Message: {exception_message}",
                exception_message=str(last_exception),
            )
        return None

    async def wait_for_state_to_be(
        self,
        entity_id: EntityID,
        states: str | list[str],
        duration: Interval | None = None,
        timeout: Interval | None = None,  # noqa: ASYNC109
    ) -> None:
        """Asynchronously wait for an entity to reach one of the specified states.

        This is an awaitable method that blocks until the condition is met or timeout occurs.

        Args:
            entity_id: The entity to monitor.
            states: Single state string or list of state strings to wait for.
            duration: If specified, entity must stay in the target state for this duration.
            timeout: Optional timeout interval. Raises asyncio.TimeoutError if exceeded.

        Raises:
            asyncio.TimeoutError: If timeout is specified and exceeded before condition is met.

        """
        # Keep track of the listener id so it can always be cancelled
        # in a finally block — even when asyncio.timeout cancels the await.
        listener_ids: list[str] = []
        try:
            if timeout is None:
                await self.__wait_for_state_to_be_implementation(
                    entity_id,
                    states,
                    duration,
                    listener_ids,
                )
            else:
                async with asyncio.timeout(timeout.total_seconds()):
                    await self.__wait_for_state_to_be_implementation(
                        entity_id,
                        states,
                        duration,
                        listener_ids,
                    )
        finally:
            for lid in listener_ids:
                self.__callbacks.cancel_callback(lid)

    async def __wait_for_state_to_be_implementation(
        self,
        entity_id: EntityID,
        states: str | list[str],
        duration: Interval | None,
        listener_ids: list[str],
    ) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        if isinstance(states, str):
            states = [states]

        async def state_callback(
            entity: EntityID,
            _attribute: str,
            _old: HassValue,
            new: HassValue,
        ) -> None:
            if new in states and not future.done():
                entity_full_state = self.get_full_state(entity)
                if duration is not None and not entity_full_state.has_been_in_current_state_for_at_least(
                    duration,
                ):
                    await asyncio.sleep(
                        (duration.to_timedelta() - entity_full_state.get_time_in_current_state()).total_seconds() + 0.5,
                    )

                    if not self.get_full_state(
                        entity,
                    ).has_been_in_current_state_for_at_least(duration):
                        return

                # Re-check after sleep — a concurrent invocation may
                # have already resolved the future, preventing InvalidStateError.
                if not future.done():
                    future.set_result(None)

        listener_result = self.__callbacks.listen_state_extended(entity_id, state_callback, immediate=True)
        if isinstance(listener_result, list):
            listener_ids.extend(listener_result)
        else:
            listener_ids.append(listener_result)

        await future

    async def wait_for_attribute_to_be(
        self,
        entity_id: EntityID,
        attribute: str,
        values: str | float | list[str | float],
        duration: Interval | None = None,
        timeout: Interval | None = None,  # noqa: ASYNC109
    ) -> None:
        """Asynchronously wait for an entity attribute to reach one of the specified values.

        Similar to wait_for_state_to_be but for attributes instead of state.

        Args:
            entity_id: The entity to monitor.
            attribute: The attribute name to monitor.
            values: Single value or list of values to wait for.
            duration: If specified, attribute must stay in the target value for this duration.
            timeout: Optional timeout interval. Raises asyncio.TimeoutError if exceeded.

        Raises:
            asyncio.TimeoutError: If timeout is specified and exceeded before condition is met.

        """
        listener_ids: list[str] = []
        try:
            if timeout is None:
                await self.__wait_for_attribute_to_be_implementation(
                    entity_id,
                    attribute,
                    values,
                    duration,
                    listener_ids,
                )
            else:
                async with asyncio.timeout(timeout.total_seconds()):
                    await self.__wait_for_attribute_to_be_implementation(
                        entity_id,
                        attribute,
                        values,
                        duration,
                        listener_ids,
                    )
        finally:
            for lid in listener_ids:
                self.__callbacks.cancel_callback(lid)

    async def __wait_for_attribute_to_be_implementation(
        self,
        entity_id: EntityID,
        attribute: str,
        values: str | float | list[str | float],
        duration: Interval | None,
        listener_ids: list[str],
    ) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        if not isinstance(values, list):
            values = [values]

        async def attribute_callback(
            entity: EntityID,
            attr: str,
            _old: HassValue,
            new: HassValue,
        ) -> None:
            if new in values and not future.done():
                entity_full_state = self.get_full_state(entity)
                attr_changed_at = entity_full_state.last_updated
                if duration is not None:
                    time_in_attr = datetime.datetime.now(datetime.UTC) - attr_changed_at
                    required_time = duration.to_timedelta()
                    if time_in_attr < required_time:
                        remaining = required_time - time_in_attr
                        await asyncio.sleep(remaining.total_seconds() + 0.5)
                        # Re-check that attribute value hasn't changed
                        if self.get_full_state(entity).attributes.get(attr) != new:
                            return

                if not future.done():
                    future.set_result(None)

        listener_result = self.__callbacks.listen_attribute_extended(
            entity_id,
            attribute,
            attribute_callback,
            immediate=True,
        )
        if isinstance(listener_result, list):
            listener_ids.extend(listener_result)
        else:
            listener_ids.append(listener_result)

        await future

    async def wait_for(
        self,
        predicate: Callable[[], bool | Awaitable[bool]],
        entities: Sequence[EntityID] | None = None,
        timeout: Interval | None = None,  # noqa: ASYNC109
    ) -> None:
        """Asynchronously wait until a predicate returns True.

        The predicate is evaluated immediately and re-evaluated whenever any of the
        specified entities change state. Supports both sync and async predicates.

        Args:
            predicate: A callable (sync or async) that returns bool. Evaluated against current state.
            entities: Optional list of entities to monitor for changes. If not specified, only the
                     initial check is performed (useful for one-shot predicates over non-HA state).
            timeout: Optional timeout interval. Raises asyncio.TimeoutError if exceeded.

        Raises:
            asyncio.TimeoutError: If timeout is specified and exceeded before predicate returns True.

        """
        listener_ids: list[str] = []
        try:
            if timeout is None:
                await self.__wait_for_implementation(predicate, entities, listener_ids)
            else:
                async with asyncio.timeout(timeout.total_seconds()):
                    await self.__wait_for_implementation(predicate, entities, listener_ids)
        finally:
            for lid in listener_ids:
                self.__callbacks.cancel_callback(lid)

    async def __wait_for_implementation(
        self,
        predicate: Callable[[], bool | Awaitable[bool]],
        entities: Sequence[EntityID] | None,
        listener_ids: list[str],
    ) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        async def evaluate_predicate() -> None:
            if future.done():
                return
            # Support both sync and async predicates
            result = predicate()
            if asyncio.iscoroutine(result):
                result = await result
            if result and not future.done():
                future.set_result(None)

        # Perform immediate check
        await evaluate_predicate()
        if future.done():
            return

        # Set up listeners on specified entities
        if entities is not None:

            async def state_change_callback(
                _entity: EntityID,
                _attribute: str,
                _old: HassValue,
                _new: HassValue,
            ) -> None:
                await evaluate_predicate()

            for entity in entities:
                listener_result = self.__callbacks.listen_state_extended(entity, state_change_callback, immediate=False)
                if isinstance(listener_result, list):
                    listener_ids.extend(listener_result)
                else:
                    listener_ids.append(listener_result)

        await future

    async def wait_for_any(
        self,
        *waiters: Awaitable[None],
        timeout: Interval | None = None,  # noqa: ASYNC109
    ) -> None:
        """Asynchronously wait for the first of multiple awaitable conditions to complete.

        Returns when the first waiter completes (successfully or by timeout). Other waiters
        are cancelled to ensure listener cleanup.

        Args:
            *waiters: Variable number of awaitable conditions (typically other wait_for_* calls).
            timeout: Optional timeout interval. Raises asyncio.TimeoutError if exceeded.

        Raises:
            asyncio.TimeoutError: If timeout is specified and exceeded before any waiter completes.

        """
        tasks: set[asyncio.Task[None]] = set()
        try:
            if timeout is None:
                await self.__wait_for_any_implementation(waiters, tasks)
            else:
                async with asyncio.timeout(timeout.total_seconds()):
                    await self.__wait_for_any_implementation(waiters, tasks)
        finally:
            # Cancel all remaining tasks to ensure their listeners are cleaned up
            for task in tasks:
                if not task.done():
                    task.cancel()

    async def __wait_for_any_implementation(
        self,
        waiters: tuple[Awaitable[None], ...],
        tasks: set[asyncio.Task[None]],
    ) -> None:
        # Wrap waiters in tasks so we can track and cancel them
        for waiter in waiters:
            # Type: ignore because asyncio.create_task accepts Awaitable in runtime
            tasks.add(asyncio.create_task(waiter))  # type: ignore[arg-type]

        if not tasks:
            return

        # Wait for first task to complete; others will be cancelled in the finally block
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)

        # Mark the winning task as found; in finally, we cancel remaining ones
        for task in done:
            exc = task.exception()
            if exc is not None:
                raise exc

    async def call_and_confirm(
        self,
        service_call: Callable[..., Awaitable[HassData | None]],
        *,
        entity_id: EntityID,
        expect_state: str | list[str],
        within: Interval,
        retry: Retry | None = None,
        **kwargs: HassValue,
    ) -> HassData | None:
        """Call a service and confirm the entity reached an expected state.

        Handles the "command sent but device ignored it" case: the service call is
        issued, then the entity's cached state is polled until it reaches one of the
        expected states or ``within`` elapses. If confirmation fails (or the service
        call itself raises), the call is retried per the ``retry`` policy.

        Example:
            await self.hass.call_and_confirm(
                self.hass.services.switch.turn_on,
                entity_id=plug,
                expect_state="on",
                within=Interval(seconds=5),
                retry=Retry(attempts=3),
            )

        Args:
            service_call: The service callable to invoke (typically a typed stub like
                ``self.hass.services.switch.turn_on``). Called with ``entity_id`` and
                any extra ``**kwargs`` on every attempt.
            entity_id: The entity the service targets and whose state is confirmed.
            expect_state: Target state(s) that confirm the command took effect.
            within: Per-attempt time budget for the entity to reach the expected state.
            retry: Optional Retry policy. ``None`` means a single attempt.
            **kwargs: Extra service data forwarded to ``service_call``.

        Returns:
            The result of the last (confirmed) service call.

        Raises:
            HassConfirmationError: If the entity never reached the expected state after
                all attempts. Carries the last observed state and last service error.

        """
        expected_states = [expect_state] if isinstance(expect_state, str) else list(expect_state)
        retry_policy = retry if retry is not None else Retry()
        max_attempts = retry_policy.get_attempts()

        within_seconds = within.total_seconds()
        poll_interval = min(0.25, max(0.01, within_seconds / 10))

        loop = asyncio.get_running_loop()
        last_error: Exception | None = None
        last_state: PrimitiveHassValue | None = None

        for attempt_index in range(max_attempts):
            if attempt_index > 0:
                wait_seconds = retry_policy.backoff_seconds_for_attempt(attempt_index)
                if wait_seconds > 0:
                    await asyncio.sleep(wait_seconds)

            try:
                result = await service_call(entity_id=entity_id, **kwargs)
            except HassApiCommandError as e:
                last_error = e
                self._wrapper.logger.warning(
                    "call_and_confirm: service call failed on attempt {attempt} of {total}. "
                    "Message: {exception_message}",
                    attempt=attempt_index + 1,
                    total=max_attempts,
                    exception_message=str(e),
                )
                continue

            # Confirm by polling the state cache until the deadline.
            deadline = loop.time() + within_seconds
            while True:
                try:
                    last_state = self.get_state_raw(entity_id)
                except HassUnknownEntityError:
                    last_state = None

                if last_state in expected_states:
                    return result

                if loop.time() >= deadline:
                    break

                await asyncio.sleep(poll_interval)

            self._wrapper.logger.warning(
                "call_and_confirm: entity {entity_id} did not reach {expected_states} "
                "within {within_seconds}s on attempt {attempt} of {total}. Last state: {last_state}",
                entity_id=entity_id,
                expected_states=expected_states,
                within_seconds=within_seconds,
                attempt=attempt_index + 1,
                total=max_attempts,
                last_state=last_state,
            )

        raise HassConfirmationError(
            entity_id=entity_id,
            expected_states=expected_states,
            last_state=last_state,
            attempts=max_attempts,
            last_error=last_error,
        )

    async def _get_cached_service_definitions(self, *, reset: bool = False) -> dict[str, ServiceDetails]:
        if self.__cached_service_definitions is None or reset is True:
            domains: dict[str, Any] = await self.get_service_definitions()

            service_definitions = {}

            for domain, services in sorted(domains.items()):
                for service, details in sorted(services.items()):
                    service_definitions[f"{domain}.{service}"] = ServiceDetails(has_response="response" in details)

            self.__cached_service_definitions = service_definitions

        return self.__cached_service_definitions

    async def search_related(
        self,
        item_type: str,
        item_id: str,
    ) -> HassData:
        """Search for entities and items related to a specific Home Assistant item.

        Args:
            item_type: Type of item to search for (e.g., "entity", "device", "area").
            item_id: The ID of the item to find relations for.

        Returns:
            Dictionary containing related items organized by type.

        """
        return await self._require_hass().search_related(item_type, item_id)

    async def send_raw_command(self, command_type: str, command_args: HassData) -> HassData | list[HassData]:
        """Send a raw WebSocket command directly to Home Assistant.

        This is a low-level method for advanced use cases not covered by other plugin methods.

        Args:
            command_type: The WebSocket command type to send.
            command_args: Dictionary of arguments for the command.

        Returns:
            The response from Home Assistant, either a single data dict or list of dicts.

        """
        return await self._require_hass().send_raw_command(command_type, command_args)

    def get_state[T](self, entity_id: EntityID[T]) -> T | None:
        """Get the state of an entity, cast to the entity's native type.

        Uses the EntityID's type information to parse and cast the state value.

        Args:
            entity_id: Typed EntityID that includes parsing logic for its domain.

        Returns:
            State value cast to the appropriate type, or None if parsing fails.

        """
        full_state: EntityState = self.get_full_state(entity_id)
        return entity_id.parse_state_typed(full_state)

    def is_available(self, entity_id: EntityID) -> bool:
        """Check if an entity is available (not unavailable or unknown).

        An entity is considered available when its state is not the string 'unavailable'
        or 'unknown'. This is useful for detecting devices that are offline or have
        become disconnected.

        Args:
            entity_id: The entity to check.

        Returns:
            True if the entity is available, False if it is unavailable or unknown.

        """
        full_state = self.get_full_state(entity_id)
        state = full_state.state
        return state not in ("unavailable", "unknown")

    def listen_availability(
        self,
        entity_id: EntityID,
        callback: Callable[[EntityID, bool], None | Awaitable[None]],
        unavailable_for: Interval | None = None,
    ) -> str:
        """Subscribe to availability changes for an entity.

        Fires the callback only when the entity transitions between available and
        unavailable (state becomes or stops being 'unavailable'/'unknown'). Plain
        state changes between two available states (e.g. on -> off) do not fire.
        The callback receives the entity_id and a boolean indicating whether the
        entity is now available.

        If unavailable_for is specified, the "became unavailable" notification is
        deferred by that duration and only fires if the entity is still unavailable
        when the window elapses. If the entity recovers within the window, both the
        unavailable notification and the matching recovery notification are
        suppressed — from the app's perspective the entity never went away.

        Args:
            entity_id: The entity to monitor.
            callback: Called on availability transitions. Signature: async def(entity_id, is_available).
            unavailable_for: Optional duration the entity must stay unavailable before the callback fires.

        Returns:
            Listener ID string that can be used to cancel the subscription.

        """
        context_logger.set(self._wrapper.logger)

        # Pending `unavailable_for` confirmation timer (a run_in callback id).
        pending_timer_id: str | None = None

        async def _invoke(entity: EntityID, available: bool) -> None:  # noqa: FBT001
            result = callback(entity, available)
            if inspect.isawaitable(result):
                await result

        async def _fire_if_still_unavailable(entity: EntityID) -> None:
            nonlocal pending_timer_id
            pending_timer_id = None
            try:
                still_unavailable = not self.is_available(entity)
            except HassUnknownEntityError:
                # The entity vanished from the cache while unavailable; that is
                # still "not available" from the app's perspective.
                still_unavailable = True
            if still_unavailable:
                await _invoke(entity, False)  # noqa: FBT003

        # Passed to listen_state_extended, which instruments it and handles
        # exceptions — no additional wrapping needed here.
        async def availability_callback(
            entity: EntityID,
            _attribute: str,
            old: HassValue,
            new: HassValue,
        ) -> None:
            nonlocal pending_timer_id

            was_available = old not in ("unavailable", "unknown")
            is_now_available = new not in ("unavailable", "unknown")

            if was_available == is_now_available:
                # Not an availability transition (e.g. on -> off, or
                # unavailable -> unknown).
                return

            self._wrapper.logger.trace(
                "Availability transition for {entity_id}: {old} -> {new}",
                entity_id=entity,
                old=old,
                new=new,
            )

            if not is_now_available:
                if unavailable_for is None:
                    await _invoke(entity, False)  # noqa: FBT003
                    return
                # Defer the notification; it only fires if the entity is still
                # unavailable when the window elapses.
                pending_timer_id = self.__callbacks.run_in(
                    unavailable_for,
                    _fire_if_still_unavailable,
                    entity,
                )
                return

            # The entity became available again.
            if pending_timer_id is not None:
                # Recovered within the `unavailable_for` window: cancel the
                # pending notification and suppress the recovery callback too.
                self.__callbacks.cancel_callback(pending_timer_id)
                pending_timer_id = None
                return

            await _invoke(entity, True)  # noqa: FBT003

        listener_id = self.__callbacks.listen_state_extended(entity_id, availability_callback)
        # listen_state_extended returns str | list[str]; since we pass a single EntityID, it's str
        return listener_id if isinstance(listener_id, str) else listener_id[0]

    def listen_entity_added(
        self,
        callback: Callable[[EntityID], None | Awaitable[None]],
        *,
        pattern: str | None = None,
        domain: str | None = None,
    ) -> str:
        """Subscribe to entity_registry_updated events for new entities.

        Fires the callback whenever a new entity is added to the Home Assistant
        registry. Optionally filter by entity ID pattern or domain.

        Args:
            callback: Called when entities are added. Signature: async def(entity_id).
            pattern: Optional fnmatch-style pattern to filter entity IDs (e.g., "light.kitchen_*").
            domain: Optional domain to filter (e.g., "light" for light.* entities).

        Returns:
            Listener ID string that can be used to cancel the subscription.

        """
        return self.__listen_entity_registry("create", callback, pattern=pattern, domain=domain)

    def listen_entity_removed(
        self,
        callback: Callable[[EntityID], None | Awaitable[None]],
        *,
        pattern: str | None = None,
        domain: str | None = None,
    ) -> str:
        """Subscribe to entity_registry_updated events for removed entities.

        Fires the callback whenever an entity is removed from the Home Assistant
        registry. Optionally filter by entity ID pattern or domain.

        Args:
            callback: Called when entities are removed. Signature: async def(entity_id).
            pattern: Optional fnmatch-style pattern to filter entity IDs (e.g., "light.kitchen_*").
            domain: Optional domain to filter (e.g., "light" for light.* entities).

        Returns:
            Listener ID string that can be used to cancel the subscription.

        """
        return self.__listen_entity_registry("remove", callback, pattern=pattern, domain=domain)

    def __listen_entity_registry(
        self,
        action: str,
        callback: Callable[[EntityID], None | Awaitable[None]],
        *,
        pattern: str | None,
        domain: str | None,
    ) -> str:
        context_logger.set(self._wrapper.logger)

        # Passed to listen_event_extended, which instruments it and handles
        # exceptions — no additional wrapping needed here.
        async def entity_registry_callback(
            _event_name: str,
            event_data: dict[str, Any],
        ) -> None:
            if event_data.get("action") != action:
                return

            entity_id_str = event_data.get("entity_id")
            if not entity_id_str:
                return

            entity_id = get_type_instance_for_entity_id(str(entity_id_str))

            if pattern is not None and not fnmatch.fnmatch(str(entity_id), pattern):
                return

            if domain is not None and entity_id.get_domain() != domain:
                return

            self._wrapper.logger.trace(
                "Entity registry `{action}` callback triggered for {entity_id}",
                action=action,
                entity_id=entity_id,
            )

            result = callback(entity_id)
            if inspect.isawaitable(result):
                await result

        return self.__callbacks.listen_event_extended(
            "entity_registry_updated",
            entity_registry_callback,
        )

    def get_state_raw(self, entity_id: EntityID) -> PrimitiveHassValue:
        """Get the current state value of an entity without any parsing.

        Returns only the state value, not the full EntityState object.

        Args:
            entity_id: The entity to get state for.

        Returns:
            The entity's current state as a primitive value (str, int, float, or bool).

        """
        return self.get_full_state(entity_id).state

    def get_ha_config(self) -> HaCoreConfig:
        """Get the cached Home Assistant core configuration.

        Returns location (latitude, longitude, elevation), unit system, time
        zone, HA version, location name, currency, country, and language. The
        snapshot is cached in HassCore — primed on connect, refreshed on the
        ``core_config_updated`` event, and re-fetched after a reconnect — so
        this call never hits the network.

        Returns:
            The current HaCoreConfig snapshot.

        Raises:
            DomovoyHassNotEnabledError: If Home Assistant is not configured.

        """
        return self._require_hass().get_ha_core_config()

    async def snapshot(
        self,
        entity_ids: Sequence[EntityID] | None = None,
        *,
        scene_id: str | None = None,
    ) -> SceneSnapshot:
        """Capture the current state of entities for later restore.

        Creates an ephemeral scene in Home Assistant containing the current
        state of the specified entities. Call :meth:`SceneSnapshot.restore`
        to reapply those states.

        Scene snapshots are ephemeral — they live only in the HA state cache
        and do not survive HA restarts.

        Args:
            entity_ids: Entities to snapshot. Can be a list of EntityID objects
                or an EntityGroup (which implements ``entities`` property).
            scene_id: Optional explicit scene entity ID. If omitted, a unique ID
                is auto-generated as ``scene.domovoy_snapshot_<uuid>``.

        Returns:
            A SceneSnapshot object. Call ``.restore()`` to replay the captured states.

        Raises:
            DomovoyHassNotEnabledError: If Home Assistant is not configured.
            HassApiCommandError: If the scene.create service call fails.

        """
        self._require_hass()  # raises DomovoyHassNotEnabledError when HA is disabled
        if entity_ids is None:
            entity_ids = []
        return await _snapshot_impl(self, entity_ids, scene_id=scene_id)

    def notify(self, service: str) -> MobileNotifier:
        """Return a :class:`~domovoy.plugins.hass.notify.MobileNotifier` for a notify service.

        A ``MobileNotifier`` provides two methods:

        - :meth:`~domovoy.plugins.hass.notify.MobileNotifier.send`: fire-and-forget push notification.
        - :meth:`~domovoy.plugins.hass.notify.MobileNotifier.ask`: send an actionable notification and
          *await* the user's tap, with optional timeout.

        Args:
            service: The notify service to target.  Pass just the suffix (e.g.
                ``"mobile_app_carlos_phone"``) or the full name
                (``"notify.mobile_app_carlos_phone"``); the ``"notify."`` prefix is
                added automatically when absent.

        Returns:
            A :class:`~domovoy.plugins.hass.notify.MobileNotifier` bound to this app's
            hass + callbacks plugins.

        Example::

            notifier = self.hass.notify("mobile_app_carlos_phone")

            # Fire-and-forget
            await notifier.send("Garage door opened", title="Security")

            # Awaitable — resolves when the user taps an action (or times out)
            choice = await notifier.ask(
                "Garage left open for 10 minutes",
                actions=["Close it", "Ignore"],
                timeout=Interval(minutes=5),
            )
            if choice == "Close it":
                await self.hass.services.cover.close_cover(entity_id=garage)

        """
        self._require_hass()  # raises DomovoyHassNotEnabledError when HA is disabled
        full_service = service if service.startswith("notify.") else f"notify.{service}"
        return MobileNotifier(self, self.__callbacks, full_service)

    # --- Recorder history and statistics -----

    async def get_history(
        self,
        entity_ids: EntityID | list[EntityID],
        *,
        start: datetime.datetime | None = None,
        end: datetime.datetime | None = None,
        last: Interval | None = None,
        minimal: bool = True,
        significant_changes_only: bool = False,
    ) -> dict[str, list[HistoricalState]]:
        """Query the HA recorder for raw state-change history.

        Wraps ``history/history_during_period``.  At least one of ``start`` or
        ``last`` must be provided.  When ``last`` is provided it is used to
        compute ``start`` as ``now() - last``; it is an error to provide both.

        Args:
            entity_ids: Single entity or list of entities to query.
            start: History window start (UTC-aware).  Mutually exclusive with ``last``.
            end: History window end (UTC-aware).  Defaults to *now*.
            last: Alternative way to express the start as an offset from *now*.
                  Mutually exclusive with ``start``.
            minimal: When ``True`` (default) HA omits attribute data from each
                     state record, drastically reducing payload size.  Set to
                     ``False`` to receive full attribute dicts.
            significant_changes_only: When ``True``, HA filters out minor state
                                      updates and only returns significant
                                      transitions.  Corresponds to the same HA
                                      option in the Logbook/History cards.

        Returns:
            Dict mapping entity_id string to a list of :class:`HistoricalState`
            objects ordered by time (oldest first).  Entities with no history in
            the window are omitted from the dict.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.
            HassHistoryError: When HA returns an error for the command.
            ValueError: When neither ``start`` nor ``last`` is given, or both are given.

        """
        if start is not None and last is not None:
            msg = "get_history: provide either 'start' or 'last', not both"
            raise ValueError(msg)
        if start is None and last is None:
            msg = "get_history: at least one of 'start' or 'last' must be provided"
            raise ValueError(msg)

        if last is not None:
            start = datetime.datetime.now(datetime.UTC) - last.to_timedelta()

        # start is guaranteed by the guards above; this branch is unreachable but
        # we assign for type narrowing without using assert (S101).
        if start is None:
            msg = "get_history: internal error — start should not be None here"
            raise RuntimeError(msg)

        if not isinstance(entity_ids, list):
            entity_ids = [entity_ids]

        hass_core = self._require_hass()
        context = ", ".join(str(e) for e in entity_ids)
        try:
            raw = await hass_core.get_history(
                entity_ids=entity_ids,
                start=start,
                end=end,
                minimal=minimal,
                significant_changes_only=significant_changes_only,
            )
        except HassApiCommandError as exc:
            raise HassHistoryError(
                command="history/history_during_period",
                context=context,
                cause=exc,
            ) from exc

        result: dict[str, list[HistoricalState]] = {}
        for entity_id_str, states in raw.items():
            if isinstance(states, list):
                result[str(entity_id_str)] = [HistoricalState.from_dict(s) for s in states]  # type: ignore[arg-type]
        return result

    async def get_statistics(
        self,
        statistic_ids: str | list[str],
        period: str,
        start: datetime.datetime,
        *,
        end: datetime.datetime | None = None,
        units: dict[str, str] | None = None,
    ) -> dict[str, list[StatRow]]:
        """Query the HA recorder for long-term statistics.

        Wraps ``recorder/statistics_during_period``.

        Args:
            statistic_ids: One or more statistic ids.  These are typically entity
                           ids for sensors with ``state_class: measurement`` or
                           ``total_increasing``, or custom ids like
                           ``"sensor:my_stat"``.
            period: Aggregation bucket size.  One of ``"5minute"``, ``"hour"``,
                    ``"day"``, ``"week"``, or ``"month"``.
            start: Window start (UTC-aware).
            end: Window end (UTC-aware).  Defaults to *now*.
            units: Optional dict mapping unit specifiers to a desired unit, e.g.
                   ``{"energy": "kWh"}``.  HA will convert values to the
                   requested unit when supported.

        Returns:
            Dict mapping statistic id to a list of :class:`StatRow` objects
            ordered by time (oldest first).  Ids with no data are omitted.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.
            HassHistoryError: When HA returns an error for the command.

        """
        if isinstance(statistic_ids, str):
            statistic_ids = [statistic_ids]

        hass_core = self._require_hass()
        context = ", ".join(statistic_ids)
        try:
            raw = await hass_core.get_statistics(
                statistic_ids=statistic_ids,
                period=period,
                start=start,
                end=end,
                units=units,
            )
        except HassApiCommandError as exc:
            raise HassHistoryError(
                command="recorder/statistics_during_period",
                context=context,
                cause=exc,
            ) from exc

        result: dict[str, list[StatRow]] = {}
        for stat_id, rows in raw.items():
            if isinstance(rows, list):
                result[str(stat_id)] = [StatRow.from_dict(r) for r in rows]  # type: ignore[arg-type]
        return result

    async def get_statistics_metadata(
        self,
        statistic_ids: str | list[str] | None = None,
    ) -> list[StatisticMetadata]:
        """Fetch metadata describing which statistic series HA knows about.

        Wraps ``recorder/get_statistics_metadata``.

        Args:
            statistic_ids: Optional list of ids to filter by.  When ``None``
                           (default) HA returns metadata for all known series.

        Returns:
            List of :class:`StatisticMetadata` objects.  May be empty when no
            series exist or none match the filter.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.
            HassHistoryError: When HA returns an error for the command.

        """
        if isinstance(statistic_ids, str):
            statistic_ids = [statistic_ids]

        hass_core = self._require_hass()
        context = str(statistic_ids) if statistic_ids else "all"
        try:
            raw = await hass_core.get_statistics_metadata(statistic_ids)
        except HassApiCommandError as exc:
            raise HassHistoryError(
                command="recorder/get_statistics_metadata",
                context=context,
                cause=exc,
            ) from exc

        return [StatisticMetadata.from_dict(m) for m in raw]  # type: ignore[arg-type]

    # --- Calendar events ----------------------------------------

    async def get_calendar_events(
        self,
        calendar: EntityID,
        start: datetime.datetime,
        end: datetime.datetime,
    ) -> list[CalendarEvent]:
        """Fetch calendar events from a Home Assistant calendar entity.

        Wraps the ``calendar/get_events`` WebSocket command.

        Args:
            calendar: The calendar entity ID (e.g. ``calendar.family``).
            start: Window start (tz-aware).
            end: Window end (tz-aware).

        Returns:
            List of :class:`~domovoy.plugins.hass.calendar.CalendarEvent` objects
            within the window. Events whose start/end are date-only (all-day) are
            converted to midnight in the configured timezone.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.

        """
        import datetime as _dt  # noqa: PLC0415
        from zoneinfo import ZoneInfo  # noqa: PLC0415

        from domovoy.core.configuration import get_main_config  # noqa: PLC0415

        hass_core = self._require_hass()
        config_tz = ZoneInfo(get_main_config().timezone)

        result = await hass_core.send_raw_command(
            "calendar/get_events",
            {
                "entity_id": str(calendar),
                "start_date_time": start.isoformat(),
                "end_date_time": end.isoformat(),
            },
        )

        events: list[CalendarEvent] = []
        if not isinstance(result, dict):
            return events

        calendar_str = str(calendar)
        calendar_data = result.get(calendar_str, {})
        if not isinstance(calendar_data, dict):
            return events

        raw_events = calendar_data.get("events", [])
        if not isinstance(raw_events, list):
            return events

        for raw in raw_events:
            if not isinstance(raw, dict):
                continue
            try:
                summary = str(raw.get("summary", ""))
                start_raw = raw.get("start", {})
                end_raw = raw.get("end", {})

                # HA sends either {"dateTime": "..."} or {"date": "YYYY-MM-DD"}
                all_day = False
                if "date" in start_raw:
                    all_day = True
                    dt_start = _dt.datetime.combine(
                        _dt.date.fromisoformat(str(start_raw["date"])),
                        _dt.time.min,
                        tzinfo=config_tz,
                    )
                    dt_end = _dt.datetime.combine(
                        _dt.date.fromisoformat(str(end_raw["date"])),
                        _dt.time.min,
                        tzinfo=config_tz,
                    )
                else:
                    dt_start = _dt.datetime.fromisoformat(str(start_raw.get("dateTime", "")))
                    dt_end = _dt.datetime.fromisoformat(str(end_raw.get("dateTime", "")))
                    if dt_start.tzinfo is None:
                        dt_start = dt_start.replace(tzinfo=config_tz)
                    if dt_end.tzinfo is None:
                        dt_end = dt_end.replace(tzinfo=config_tz)

                events.append(
                    CalendarEvent(
                        summary=summary,
                        start=dt_start,
                        end=dt_end,
                        all_day=all_day,
                        description=raw.get("description") or None,
                        location=raw.get("location") or None,
                    ),
                )
            except Exception as e:
                self._wrapper.logger.warning(
                    "Skipping malformed calendar event: {error}",
                    error=str(e),
                )

        return events

    # --- To-do items ----------------------------------------

    async def get_todo_items(
        self,
        list_entity: EntityID,
        status: str | None = None,
    ) -> list[TodoItem]:
        """Fetch to-do items from a Home Assistant to-do list entity.

        Wraps the ``todo/get_items`` service call.

        Args:
            list_entity: The to-do list entity ID (e.g. ``todo.chores``).
            status: Optional status filter (e.g., ``"needs_action"``).
                    Omit to retrieve all items regardless of status.

        Returns:
            List of :class:`~domovoy.plugins.hass.todo.TodoItem` objects.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.

        """
        from domovoy.plugins.hass.todo import TodoItem  # noqa: PLC0415

        hass_core = self._require_hass()

        service_data: dict[str, Any] = {"entity_id": str(list_entity)}
        if status:
            service_data["status"] = status

        result = await hass_core.call_service(
            domain="todo",
            service="get_items",
            service_data=service_data,
        )

        items: list[TodoItem] = []
        if not isinstance(result, dict):
            return items

        raw_items = result.get("items", [])
        if not isinstance(raw_items, list):
            return items

        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            try:
                summary = str(raw.get("summary", ""))
                uid = str(raw.get("uid", ""))
                status_val = str(raw.get("status", "needs_action"))

                # due is optional and may be a date string
                due = None
                due_raw = raw.get("due")
                if due_raw:
                    import datetime as _dt  # noqa: PLC0415

                    try:
                        due = _dt.date.fromisoformat(str(due_raw))
                    except ValueError, TypeError:
                        pass

                description_val = raw.get("description")
                description = str(description_val) if description_val else None

                items.append(
                    TodoItem(
                        summary=summary,
                        uid=uid,
                        status=status_val,
                        due=due,
                        description=description,
                    ),
                )
            except Exception as e:
                self._wrapper.logger.warning(
                    "Skipping malformed to-do item: {error}",
                    error=str(e),
                )

        return items

    async def add_todo_item(
        self,
        list_entity: EntityID,
        summary: str,
        due: datetime.date | None = None,
        description: str | None = None,
    ) -> None:
        """Add a to-do item to a Home Assistant to-do list.

        Wraps the ``todo.add_item`` service call.

        Args:
            list_entity: The to-do list entity ID (e.g. ``todo.chores``).
            summary: The to-do item title.
            due: Optional due date (date-only, not a datetime).
            description: Optional longer description or notes.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.

        """
        hass_core = self._require_hass()

        service_data: dict[str, Any] = {
            "entity_id": str(list_entity),
            "item": summary,
        }
        if due:
            service_data["due_date"] = due.isoformat()
        if description:
            service_data["description"] = description

        await hass_core.call_service(
            domain="todo",
            service="add_item",
            service_data=service_data,
        )

    async def update_todo_item(
        self,
        list_entity: EntityID,
        item_uid: str,
        summary: str | None = None,
        due: datetime.date | None = None,
        description: str | None = None,
    ) -> None:
        """Update a to-do item in a Home Assistant to-do list.

        Wraps the ``todo.update_item`` service call.

        Args:
            list_entity: The to-do list entity ID (e.g. ``todo.chores``).
            item_uid: The unique identifier of the item to update.
            summary: Optional new title.
            due: Optional new due date (date-only).
            description: Optional new description.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.

        """
        hass_core = self._require_hass()

        service_data: dict[str, Any] = {
            "entity_id": str(list_entity),
            "item": item_uid,
        }
        if summary is not None:
            service_data["rename"] = summary
        if due is not None:
            service_data["due_date"] = due.isoformat()
        if description is not None:
            service_data["description"] = description

        await hass_core.call_service(
            domain="todo",
            service="update_item",
            service_data=service_data,
        )

    async def complete_todo_item(
        self,
        list_entity: EntityID,
        item_uid: str,
    ) -> None:
        """Mark a to-do item as completed.

        Wraps the ``todo.update_item`` service call with ``status: completed``.

        Args:
            list_entity: The to-do list entity ID (e.g. ``todo.chores``).
            item_uid: The unique identifier of the item to complete.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.

        """
        hass_core = self._require_hass()

        await hass_core.call_service(
            domain="todo",
            service="update_item",
            service_data={
                "entity_id": str(list_entity),
                "item": item_uid,
                "status": "completed",
            },
        )

    async def remove_todo_item(
        self,
        list_entity: EntityID,
        item_uid: str,
    ) -> None:
        """Remove a to-do item from a Home Assistant to-do list.

        Wraps the ``todo.remove_item`` service call.

        Args:
            list_entity: The to-do list entity ID (e.g. ``todo.chores``).
            item_uid: The unique identifier of the item to remove.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.

        """
        hass_core = self._require_hass()

        await hass_core.call_service(
            domain="todo",
            service="remove_item",
            service_data={
                "entity_id": str(list_entity),
                "item": item_uid,
            },
        )

    # --- Device trigger discovery ----------------------------

    async def list_device_triggers(
        self,
        device: Device | str,
    ) -> list[DeviceTriggerInfo]:
        """List device triggers supported by a device.

        Queries Home Assistant's ``device_automation/trigger/list`` command to discover
        which device-trigger automation types a device supports (e.g., button press
        types for a Hue dimmer). The discovered triggers can be converted to
        :class:`~domovoy.plugins.hass.triggers.DeviceTrigger` builders ready for use
        with :meth:`listen_trigger`.

        Args:
            device: A :class:`~domovoy.plugins.hass.registry.Device` object from the
                registry, or a device ID string.

        Returns:
            A list of :class:`DeviceTriggerInfo` instances, one per supported trigger
            type. Empty list if the device has no automation triggers.

        Raises:
            DomovoyHassNotEnabledError: When Home Assistant is not configured.
            HassApiCommandError: When the command fails (device not found, HA error).

        Example::

            device = self.hass.registry.device("hue_dimmer_01")
            if device:
                triggers = await self.hass.list_device_triggers(device)
                for trigger_info in triggers:
                    if trigger_info.subtype == "single":
                        await self.hass.listen_trigger(
                            trigger_info.to_trigger(),
                            self.on_button_press,
                        )

        """
        from domovoy.plugins.hass.triggers import DeviceTriggerInfo  # noqa: PLC0415

        hass_core = self._require_hass()
        device_id = device.id if isinstance(device, Device) else str(device)

        result = await hass_core.send_raw_command(
            "device_automation/trigger/list",
            {"device_id": device_id},
        )

        if not isinstance(result, list):
            return []

        triggers: list[DeviceTriggerInfo] = []
        for item in result:
            if not isinstance(item, dict):
                continue
            try:
                triggers.append(DeviceTriggerInfo.from_dict(device_id, item))
            except ValueError, TypeError:
                # Skip malformed entries; log at debug if needed
                continue

        return triggers

    # --- Entity groups ----------------------------------------
    # --- Conversation / Assist bridge -------------------------

    async def converse(
        self,
        text: str,
        language: str | None = None,
        agent_id: str | None = None,
        conversation_id: str | None = None,
    ) -> ConversationResult:
        """Send text to Home Assistant's Assist pipeline and get a typed response.

        Wraps the ``conversation/process`` WebSocket command. Use this to pipe
        user input (voice transcripts, webhooks, etc.) into HA's conversation
        engine and receive the response text, detected intent, and a
        conversation ID for multi-turn follow-ups.

        Args:
            text: The user input text (e.g., "turn on the hallway light").
            language: Optional BCP 47 language code (e.g., ``"en"``). If omitted,
                HA uses its configured language.
            agent_id: Optional agent name (e.g., ``"homeassistant"``). If omitted,
                HA uses the default.
            conversation_id: Optional UUID from a prior response to continue a
                conversation thread. Omit for a new conversation.

        Returns:
            A :class:`~domovoy.plugins.hass.conversation.ConversationResult` with
            response_type, response_text, intent (if recognized), and
            conversation_id for follow-ups.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.

        Examples:
            Single-turn request:

            >>> result = await self.hass.converse("turn on the kitchen light")
            >>> print(result.response_text)
            >>> print(result.conversation_id)  # Save for follow-ups

            Multi-turn conversation:

            >>> result1 = await self.hass.converse("activate party mode")
            >>> result2 = await self.hass.converse(
            ...     "make it brighter",
            ...     conversation_id=result1.conversation_id
            ... )

        """
        from domovoy.plugins.hass.conversation import ConversationResult  # noqa: PLC0415

        hass_core = self._require_hass()

        payload: dict[str, Any] = {"text": str(text)}
        if language is not None:
            payload["language"] = str(language)
        if agent_id is not None:
            payload["agent_id"] = str(agent_id)
        if conversation_id is not None:
            payload["conversation_id"] = str(conversation_id)

        result = await hass_core.send_raw_command("conversation/process", payload)

        if not isinstance(result, dict):
            # Malformed response; return a safe default error
            return ConversationResult(
                response_type="error",
                response_text="No response from Assist pipeline",
                conversation_id=conversation_id or "",
            )

        return ConversationResult.from_dict(result)

    async def listen_sentence(
        self,
        sentences: str | Sequence[str],
        callback: Callable[..., Awaitable[None] | None],
    ) -> str:
        """Subscribe to Home Assistant sentence triggers for voice commands.

        Register a callback to fire when any of the given sentence patterns are
        spoken and recognized by HA. Use this to route voice commands into
        Python automations instead of HA blueprints or automations.

        Args:
            sentences: One sentence pattern (string) or a list of patterns.
                Each pattern is matched case-insensitively against the recognized
                text. HA sentence matching is managed by the Assist integration.
            callback: Async or sync callable. Receives no arguments; sentence
                triggering does not pass the recognized text to the callback
                (inspect HA's ``conversation_id`` via a separate call if needed).

        Returns:
            A callback ID suitable for :meth:`CallbacksPlugin.cancel_callback`.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.

        Examples:
            One sentence:

            >>> await self.hass.listen_sentence("turn off all lights", self.on_lights_off)

            Multiple patterns:

            >>> await self.hass.listen_sentence(
            ...     ["open the pool", "pool party", "activate pool"],
            ...     self.on_pool_command
            ... )

            With async callback:

            >>> async def on_activate(self):
            ...     await self.hass.services.light.turn_on(entity_id=e.light.main)
            >>>
            >>> await self.hass.listen_sentence("activate scene", on_activate)

        """
        self._require_hass()

        # Normalize to list
        sentence_list = [sentences] if isinstance(sentences, str) else list(sentences)

        # For each sentence, register a conversation trigger listening for the text
        # via listen_trigger with a raw trigger dict per the sketch.
        # Since listen_trigger expects trigger_vars in the callback,
        # we wrap the user callback to accept and discard them.
        def wrapper_callback(_trigger_vars: HassData) -> None | Awaitable[None]:
            return callback()

        callback_ids: list[str] = []
        for sentence in sentence_list:
            trigger_dict: HassData = {
                "platform": "conversation",
                "text": str(sentence),
            }
            cid = await self.listen_trigger(trigger_dict, wrapper_callback)
            callback_ids.append(cid)

        # Return the first callback ID as the handle; all are linked
        # (cancelling the first doesn't cancel the rest, but they're all
        # semantically from the same listen_sentence call)
        if callback_ids:
            return callback_ids[0]

        # Fallback (should not happen if listen_trigger succeeds)
        return ""

    def group(self, entity_ids: Sequence[EntityID]) -> EntityGroup:
        """Create an :class:`~domovoy.plugins.hass.entity_group.EntityGroup` over *entity_ids*.

        The group provides aggregate reads (``all``/``any``/``count_where``/
        ``states``/``min``/``max``/``mean``) backed by the live state cache and is
        the argument to :meth:`~domovoy.plugins.callbacks.CallbacksPlugin.listen_group`.

        Groups can be seeded from the registry::

            # All lights in the kitchen
            kitchen_lights = self.hass.group(
                self.hass.registry.entities(area="kitchen", domain="light")
            )

            # Explicit list
            doors = self.hass.group([
                e.binary_sensor.front_door,
                e.binary_sensor.back_door,
            ])

            doors.all("off")          # True when every door is closed
            doors.any("on")           # True when any door is open
            doors.count_where("on")   # integer
            doors.entities_in("on")   # list[EntityID] of open doors
            doors.min() / doors.max() / doors.mean()  # numeric aggregation

        Args:
            entity_ids: The member entities.  Duplicates are silently removed
                (first occurrence wins).  Accepts any iterable of EntityID.

        Raises:
            DomovoyHassNotEnabledError: When HA is not configured.

        """
        hass_core = self._require_hass()
        return EntityGroup(list(entity_ids), hass_core)


def wrap_entity_id_as_list(val: EntityID | Sequence[EntityID]) -> list[EntityID]:
    """Convert a single EntityID or sequence of EntityIDs into a list.

    Utility function to normalize entity ID arguments that can be either single or multiple values.

    Args:
        val: Single EntityID or sequence of EntityIDs.

    Returns:
        List containing the EntityID(s).

    """
    if isinstance(val, Sequence):
        return list(val)

    return [val]
