from __future__ import annotations

from pathlib import Path
from typing import Protocol, cast

import pytest

from domovoy.core.collect import CollectedApp, collect_registrations
from domovoy.core.validate import validate
from domovoy.plugins.callbacks.webhook_data import PlainTextBody, WebhookResponseValue
from domovoy.plugins.hass.domains import BinarySensorEntity, CoverEntity, LightEntity
from domovoy.plugins.servents.entities import ServEntSensor
from domovoy.testing import TestHarness


EXAMPLES_DIR = Path(__file__).parents[1] / "examples"
EXAMPLE_FILES = sorted(EXAMPLES_DIR.glob("*_apps.py"))


class WebhookIngesterApp(Protocol):
    last_alert: ServEntSensor

    async def _on_alert(self, body: PlainTextBody) -> WebhookResponseValue: ...


def _collect_one(path: Path) -> CollectedApp:
    result = collect_registrations([str(path)])
    assert not result.import_errors
    active = [app for app in result.apps if not app.ignored]
    assert len(active) == 1
    return active[0]


@pytest.mark.parametrize("path", EXAMPLE_FILES, ids=lambda path: path.name)
def test_example_collects_and_validates_without_config(path: Path) -> None:
    collected = _collect_one(path)

    result = validate(None, [str(path)])

    assert result.errors == []
    assert collected.app_name in result.app_names


async def test_motion_light_example_turns_light_on_and_off() -> None:
    motion = BinarySensorEntity("binary_sensor.your_motion_sensor")
    light = LightEntity("light.your_light")

    async with TestHarness.from_module(
        EXAMPLES_DIR / "motion_light_apps.py",
        initial_states=[
            (motion, "off", {}),
            (light, "off", {}),
        ],
    ) as harness:
        await harness.inject_state(motion, "on")
        await harness.advance_time(2)

        harness.service_calls.assert_called_with("light.turn_on", entity_id=light)

        harness.service_calls.clear()
        await harness.inject_state(motion, "off")
        await harness.advance_time(5)

        harness.service_calls.assert_called_with("light.turn_off", entity_id=light)


async def test_webhook_ingester_example_updates_servent_sensor() -> None:
    async with TestHarness.from_module(EXAMPLES_DIR / "webhook_ingester_apps.py") as harness:
        assert harness.app is not None
        assert harness.hass_core is not None
        app = cast("WebhookIngesterApp", harness.app)

        response = await app._on_alert(PlainTextBody("garage opened"))

        assert isinstance(response, dict)
        assert response["status"] == "accepted"
        matches = harness.hass_core.get_entity_id_by_attribute(
            "servent_id",
            app.last_alert.entity_config.servent_id,
        )
        assert matches
        state = harness.hass_core.get_state(matches[0])
        assert state is not None
        assert state.state == "garage opened"


async def test_state_machine_example_mirrors_state_to_servent_sensor() -> None:
    door = CoverEntity("cover.your_garage_door")

    async with TestHarness.from_module(
        EXAMPLES_DIR / "state_machine_apps.py",
        initial_states=[(door, "closed", {})],
    ) as harness:
        assert harness.hass_core is not None
        await harness.inject_state(door, "open")

        matches = harness.hass_core.get_entity_id_by_attribute(
            "servent_id",
            "garage_door_state_machine-door_state",
        )
        assert matches
        state = harness.hass_core.get_state(matches[0])
        assert state is not None
        assert state.state == "open"
