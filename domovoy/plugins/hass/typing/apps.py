import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.types import Interval
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
from domovoy.plugins.hass.types import EntityID

from .entities import generate_stub_file_for_synthetic_entities
from .services import (
    generate_stub_file_for_synthetic_services,
)


@dataclass
class HassSyntheticServiceStubUpdaterConfig(AppConfigBase):
    stub_path: str
    dump_hass_services_json: bool = False


class HassSyntheticServiceStubUpdater(AppBase[HassSyntheticServiceStubUpdaterConfig]):
    async def initialize(self) -> None:
        if not self.hass.is_enabled():
            self.log.warning("HASS is not enabled. HassSyntheticServiceStubUpdater Can't run ")
            return

        self.callbacks.listen_event_extended(
            "homeassistant_started",
            self.homeassistant_started_event_handler,
        )
        self.log.info("HassSyntheticServiceStubUpdater is initializing")
        await self.update_stubs()

    async def homeassistant_started_event_handler(
        self,
        _event_name: str,
        _event_data: dict[str, Any],
    ) -> None:
        self.log.info("Home Assistant Started")
        await self.update_stubs()

    async def update_stubs(self) -> None:
        self.log.info("Updating Home Assitant Services Stub File")
        # Creating directories and writing files are blocking; push them off the event
        # loop to avoid stalling the WebSocket receiver on slow storage.
        await asyncio.to_thread(
            Path(self.config.stub_path).parent.mkdir,
            parents=True,
            exist_ok=True,
        )

        services_definitions = await self.hass.get_service_definitions()
        await asyncio.to_thread(
            generate_stub_file_for_synthetic_services,
            services_definitions,
            self.config.stub_path,
            save_domains_as_json=self.config.dump_hass_services_json,
        )


@dataclass
class HassSyntheticEntitiesStubUpdaterConfig(AppConfigBase):
    stub_path: str
    update_frequency: Interval = field(default_factory=lambda: Interval(seconds=5))


class HassSyntheticEntitiesStubUpdater(AppBase[HassSyntheticEntitiesStubUpdaterConfig]):
    __registered_entities: frozenset[EntityID] = frozenset()

    async def initialize(self) -> None:
        if not self.hass.is_enabled():
            self.log.warning("HASS is not enabled. HassSyntheticEntitiesStubUpdater Can't run ")
            return

        self.__registered_entities: frozenset[EntityID] = frozenset()
        self.log.info("HassSyntheticEntitiesStubUpdater is initializing")
        self.callbacks.run_every(self.config.update_frequency, self.update_stubs, "now")

    async def update_stubs(self) -> None:
        entity_ids = self.hass.get_all_entity_ids()
        entity_states = self.hass.get_all_entities()

        if entity_ids == self.__registered_entities:
            self.log.trace("No updates to registered entities")
            return

        self.log.info("Updating Home Assitant Entities Stub File")
        # Creating the directory is blocking; push it off the event loop.
        await asyncio.to_thread(
            Path(self.config.stub_path).parent.mkdir,
            parents=True,
            exist_ok=True,
        )

        domains: dict[str, set[str]] = {}

        for entity_id in entity_ids:
            if isinstance(entity_id, str):
                self.log.warning(
                    "Detected an string in a list that should only contain EntityIDs: '{entity_id}'",
                    entity_id=entity_id,
                )
                entity_id = get_type_instance_for_entity_id(entity_id)  # noqa: PLW2901

            domain = entity_id.get_domain()
            entity = entity_id.get_entity_name()

            if domain not in domains:
                domains[domain] = set()

            domains[domain].add(entity)

        self.__registered_entities = entity_ids

        sensor_info: dict[str, tuple[str, list[str] | None]] = {}
        select_info: dict[str, list[str]] = {}

        for entity_state in entity_states:
            if entity_state.entity_id.get_domain() == "sensor":
                state_class = entity_state.attributes.get("state_class")
                device_class = entity_state.attributes.get("device_class")
                options = None

                if device_class is None and state_class is not None:
                    device_class = "domovoy_number"

                if device_class == "enum":
                    options = [str(x) for x in entity_state.attributes.get("options", [])]  # type: ignore

                sensor_info[entity_state.entity_id.get_entity_name()] = (str(device_class), options)

            elif entity_state.entity_id.get_domain() == "select":
                options = [str(x) for x in entity_state.attributes.get("options", [])]  # type: ignore
                select_info[entity_state.entity_id.get_entity_name()] = options

        # File I/O in generate_stub_file_for_synthetic_entities is
        # also blocking; push it to a thread.
        await asyncio.to_thread(
            generate_stub_file_for_synthetic_entities,
            domains,
            self.config.stub_path,
            sensor_info,
            select_info,
        )
