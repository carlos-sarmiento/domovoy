"""Presence and zone helpers for the Hass plugin.

This module provides convenience methods for working with person and device_tracker
entities, along with zone-based presence detection.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from domovoy.plugins.hass.domains import DeviceTrackerEntity, PersonEntity, ZoneEntity
from domovoy.plugins.hass.exceptions import HassUnknownEntityError
from domovoy.plugins.hass.types import EntityID, HassValue

if TYPE_CHECKING:
    from domovoy.plugins.callbacks import CallbacksPlugin
    from domovoy.plugins.hass import HassPlugin


class PresenceHelper:
    """Helper for querying and listening to presence state."""

    def __init__(self, hass_plugin: HassPlugin) -> None:
        self.__hass_plugin = hass_plugin
        self.__callbacks: CallbacksPlugin | None = None

    def register_callbacks_plugin(self, callbacks: CallbacksPlugin) -> None:
        """Register the callbacks plugin for state listening.

        Internal method called by HassPlugin.prepare().

        Args:
            callbacks: The CallbacksPlugin instance for state listeners.

        """
        self.__callbacks = callbacks

    def __zone_state_names(self, zone_id: EntityID) -> tuple[str, ...]:
        """Return the state strings a person/tracker reports while in this zone.

        HA sets a person/device_tracker state to the zone's **friendly name**
        (e.g. ``"Work"``), not its entity-id slug (``work``). We accept both the
        friendly name and the slug so matching works whether or not the zone has
        a custom name, and falls back gracefully when the zone isn't cached.
        """
        slug = zone_id.get_entity_name()
        names: list[str] = [slug]
        try:
            full_state = self.__hass_plugin.get_full_state(zone_id)
        except HassUnknownEntityError:
            return tuple(names)
        friendly = full_state.attributes.get("friendly_name")
        if isinstance(friendly, str) and friendly and friendly not in names:
            names.append(friendly)
        return tuple(names)

    def is_home(self, entity: PersonEntity | DeviceTrackerEntity) -> bool:
        """Check if a person or device tracker is home.

        A person/device is considered home if their state is "home" or the name
        of any zone entity. Not home means the state is "not_home".

        Args:
            entity: A PersonEntity or DeviceTrackerEntity to check.

        Returns:
            True if the entity's state is "home" or a zone name, False otherwise.

        Raises:
            DomovoyHassNotEnabledError: If Home Assistant is not configured.

        """
        try:
            state = self.__hass_plugin.get_state_raw(entity)
        except HassUnknownEntityError:
            # Entity doesn't exist in cache
            return False

        if state == "home":
            return True

        # Check if state matches a zone's friendly name (or slug)
        if isinstance(state, str):
            zone_entities = self.__hass_plugin.get_all_entity_ids()
            for zone_id in zone_entities:
                if zone_id.get_domain() == "zone" and state in self.__zone_state_names(zone_id):
                    return True

        return False

    def anyone_home(self) -> bool:
        """Check if any person or device tracker is home.

        Returns:
            True if at least one person or device tracker has state "home" or
            a zone name, False if all are "not_home".

        Raises:
            DomovoyHassNotEnabledError: If Home Assistant is not configured.

        """
        all_entities = self.__hass_plugin.get_all_entity_ids()

        for entity_id in all_entities:
            domain = entity_id.get_domain()
            if domain not in ("person", "device_tracker"):
                continue

            try:
                state = self.__hass_plugin.get_state_raw(entity_id)
            except HassUnknownEntityError:
                continue

            if state == "home":
                return True

            # Check if state matches a zone's friendly name (or slug)
            if isinstance(state, str):
                for zone_id in all_entities:
                    if zone_id.get_domain() == "zone" and state in self.__zone_state_names(zone_id):
                        return True

        return False

    def who_is_in(self, zone: ZoneEntity) -> list[PersonEntity | DeviceTrackerEntity]:
        """Get all people and device trackers in a specific zone.

        Args:
            zone: A ZoneEntity to check for occupants.

        Returns:
            List of PersonEntity/DeviceTrackerEntity objects whose state matches
            the zone name.

        Raises:
            DomovoyHassNotEnabledError: If Home Assistant is not configured.

        """
        zone_names = self.__zone_state_names(zone)
        all_entities = self.__hass_plugin.get_all_entity_ids()
        result: list[PersonEntity | DeviceTrackerEntity] = []

        for entity_id in all_entities:
            domain = entity_id.get_domain()
            if domain not in ("person", "device_tracker"):
                continue

            try:
                state = self.__hass_plugin.get_state_raw(entity_id)
            except HassUnknownEntityError:
                continue

            if state in zone_names:
                if domain == "person":
                    result.append(PersonEntity(str(entity_id)))
                else:
                    result.append(DeviceTrackerEntity(str(entity_id)))

        return result

    async def listen_zone(
        self,
        person: PersonEntity | DeviceTrackerEntity,
        zone: ZoneEntity,
        *,
        on_enter: Callable[[], None | Awaitable[None]] | None = None,
        on_leave: Callable[[], None | Awaitable[None]] | None = None,
    ) -> list[str]:
        """Listen for a person entering or leaving a zone.

        Fires on_enter when the person's state changes TO the zone name, and
        on_leave when it changes FROM the zone name to another state.

        Args:
            person: A PersonEntity or DeviceTrackerEntity to monitor.
            zone: A ZoneEntity to track presence in.
            on_enter: Optional callback when person enters zone.
            on_leave: Optional callback when person leaves zone.

        Returns:
            List of callback IDs that can be cancelled via cancel_callback.

        Raises:
            DomovoyHassNotEnabledError: If Home Assistant is not configured.

        """
        zone_names = self.__zone_state_names(zone)
        listener_ids: list[str] = []

        async def state_callback(
            _entity: EntityID,
            _attribute: str,
            old: HassValue,
            new: HassValue,
        ) -> None:
            was_in = old in zone_names
            is_in = new in zone_names

            # Entry: state changes TO the zone (by friendly name or slug)
            if is_in and not was_in and on_enter is not None:
                result = on_enter()
                if isinstance(result, Awaitable):
                    await result

            # Exit: state changes FROM the zone
            if was_in and not is_in and on_leave is not None:
                result = on_leave()
                if isinstance(result, Awaitable):
                    await result

        if self.__callbacks is None:
            raise RuntimeError("Callbacks plugin not registered in PresenceHelper")

        listener_result = self.__callbacks.listen_state_extended(
            person,
            state_callback,
            immediate=False,
        )
        if isinstance(listener_result, list):
            listener_ids.extend(listener_result)
        else:
            listener_ids.append(listener_result)

        return listener_ids
