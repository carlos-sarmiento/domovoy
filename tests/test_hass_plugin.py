from __future__ import annotations

from typing import Any

from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.domains import LightEntity
from domovoy.plugins.hass.exceptions import HassApiCommandError
from domovoy.plugins.hass.types import EntityID, HassData


class FakeHassCore:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def entity_exists_in_cache(self, _entity_id: EntityID) -> bool:
        return True

    async def call_service(
        self,
        *,
        domain: str,
        service: str,
        service_data: HassData | None = None,
        entity_id: EntityID | list[EntityID] | None = None,
        area_id: str | list[str] | None = None,
        floor_id: str | list[str] | None = None,
        device_id: str | list[str] | None = None,
        label_id: str | list[str] | None = None,
        return_response: bool = False,
    ) -> HassData | None:
        self.calls.append(
            {
                "domain": domain,
                "service": service,
                "service_data": service_data,
                "entity_id": entity_id,
                "return_response": return_response,
            },
        )

        if len(self.calls) == 1:
            raise HassApiCommandError(
                command_id=1,
                code=-1,
                message="Service call requires responses but caller did not ask for responses",
                full_response={},
                original_command={},
            )

        return {"response": "ok"}


async def test_call_service_response_retry_keeps_target_entity_id(mock_app_wrapper):
    hass_core = FakeHassCore()
    plugin = HassPlugin("hass", mock_app_wrapper, hass_core)  # type: ignore[arg-type]
    entity_id = LightEntity("light.kitchen")

    result = await plugin.call_service("light.turn_on", entity_id=entity_id)

    assert result == {"response": "ok"}
    assert len(hass_core.calls) == 2
    assert hass_core.calls[0]["entity_id"] == entity_id
    assert hass_core.calls[1]["entity_id"] == entity_id
    assert hass_core.calls[0]["return_response"] is False
    assert hass_core.calls[1]["return_response"] is True
