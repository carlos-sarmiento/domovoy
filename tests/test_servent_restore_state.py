"""Tests for explicit state persistence/restore semantics.

The ``restore_state`` flag is selected through ``ExtraConfig`` and carried by
the calendar-versioned data model on every entity config. Wire contract:

- ``restore_state=False`` sends ``restore_state: false``.
- Default / ``restore_state=True`` sends ``restore_state: true``.
"""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from domovoy.core.app_infra import AppStatus
from domovoy.plugins.servents import ExtraConfig, ServentsPlugin

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_servents_plugin() -> tuple[ServentsPlugin, MagicMock]:
    wrapper = MagicMock()
    wrapper.get_app_name_for_logs.return_value = "test_app"
    wrapper.logger = MagicMock()
    wrapper.status = AppStatus.RUNNING

    plugin = ServentsPlugin("servents", wrapper)

    mock_hass = MagicMock()
    mock_hass.services.servents.create_entity = AsyncMock()
    mock_hass.services.servents.update_state = AsyncMock()
    # Entity is "already visible" in the state cache so wait_for_creation
    # returns immediately without polling or event listening.
    mock_hass.get_entity_id_by_attribute.return_value = ["sensor.test_app_x"]

    mock_callbacks = MagicMock()
    mock_meta = MagicMock()
    mock_meta.get_app_name.return_value = "test_app"
    mock_meta.get_module_name.return_value = "test_module"
    mock_meta.get_class_name.return_value = "TestClass"

    plugin_for_test = cast("Any", plugin)
    plugin_for_test._ServentsPlugin__hass = mock_hass
    plugin_for_test._ServentsPlugin__callbacks = mock_callbacks
    plugin_for_test._ServentsPlugin__meta = mock_meta

    plugin.post_prepare()
    return plugin, mock_hass


def _sent_entity_payload(mock_hass: MagicMock) -> dict[str, Any]:
    mock_hass.services.servents.create_entity.assert_awaited_once()
    call_kwargs = mock_hass.services.servents.create_entity.await_args.kwargs
    entities = call_kwargs["entities"]
    assert len(entities) == 1
    return entities[0]


# ---------------------------------------------------------------------------
# ExtraConfig surface
# ---------------------------------------------------------------------------


class TestExtraConfigRestoreState:
    def test_default_is_true(self) -> None:
        assert ExtraConfig().restore_state is True

    def test_explicit_false(self) -> None:
        assert ExtraConfig(restore_state=False).restore_state is False


# ---------------------------------------------------------------------------
# Wire contract: flag is explicit for both values
# ---------------------------------------------------------------------------


class TestRestoreStateWireContract:
    async def test_sensor_default_sends_true(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_sensor(servent_id="temp", name="Temperature")

        payload = _sent_entity_payload(mock_hass)
        assert payload["restore_state"] is True

    async def test_sensor_explicit_true_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_sensor(
            servent_id="temp",
            name="Temperature",
            creation_config=ExtraConfig(restore_state=True),
        )

        payload = _sent_entity_payload(mock_hass)
        assert payload["restore_state"] is True

    async def test_sensor_false_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_sensor(
            servent_id="runtime_today",
            name="Runtime Today",
            default_state=0,
            creation_config=ExtraConfig(restore_state=False),
        )

        payload = _sent_entity_payload(mock_hass)
        assert payload["restore_state"] is False
        # The rest of the payload is unaffected.
        assert payload["servent_id"] == "test_app-runtime_today"
        assert payload["default_state"] == 0

    async def test_binary_sensor_false_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_binary_sensor(
            servent_id="motion",
            name="Motion",
            creation_config=ExtraConfig(restore_state=False),
        )

        assert _sent_entity_payload(mock_hass)["restore_state"] is False

    async def test_switch_false_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_switch(
            servent_id="pump",
            name="Pump",
            creation_config=ExtraConfig(restore_state=False),
        )

        assert _sent_entity_payload(mock_hass)["restore_state"] is False

    async def test_number_false_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_number(
            servent_id="target",
            name="Target",
            mode="slider",
            creation_config=ExtraConfig(restore_state=False),
        )

        assert _sent_entity_payload(mock_hass)["restore_state"] is False

    async def test_select_false_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_select(
            servent_id="mode",
            name="Mode",
            options=["a", "b"],
            creation_config=ExtraConfig(restore_state=False),
        )

        assert _sent_entity_payload(mock_hass)["restore_state"] is False

    async def test_text_false_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_text(
            servent_id="msg",
            name="Message",
            creation_config=ExtraConfig(restore_state=False),
        )

        assert _sent_entity_payload(mock_hass)["restore_state"] is False

    async def test_date_false_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_date(
            servent_id="vacation_end",
            name="Vacation End",
            creation_config=ExtraConfig(restore_state=False),
        )

        assert _sent_entity_payload(mock_hass)["restore_state"] is False

    async def test_time_false_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_time(
            servent_id="wake",
            name="Wake",
            creation_config=ExtraConfig(restore_state=False),
        )

        assert _sent_entity_payload(mock_hass)["restore_state"] is False

    async def test_datetime_false_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_datetime(
            servent_id="last_run",
            name="Last Run",
            creation_config=ExtraConfig(restore_state=False),
        )

        assert _sent_entity_payload(mock_hass)["restore_state"] is False

    async def test_event_false_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_event(
            servent_id="doorbell",
            name="Doorbell",
            event_types=["pressed"],
            creation_config=ExtraConfig(restore_state=False),
        )

        assert _sent_entity_payload(mock_hass)["restore_state"] is False

    async def test_light_false_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        async def on_command(command: Any) -> None: ...

        await plugin.create_light(
            servent_id="lamp",
            name="Lamp",
            on_command=on_command,
            creation_config=ExtraConfig(restore_state=False),
        )

        assert _sent_entity_payload(mock_hass)["restore_state"] is False

    async def test_climate_false_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        async def on_command(command: Any) -> None: ...

        await plugin.create_climate(
            servent_id="office_heat",
            name="Office Heater",
            on_command=on_command,
            hvac_modes=["off", "heat"],
            creation_config=ExtraConfig(restore_state=False),
        )

        assert _sent_entity_payload(mock_hass)["restore_state"] is False

    async def test_lock_default_sends_true(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        async def on_command(command: Any) -> None: ...

        await plugin.create_lock(
            servent_id="gate",
            name="Gate",
            on_command=on_command,
        )

        assert _sent_entity_payload(mock_hass)["restore_state"] is True

    async def test_button_via_listen_button_press_false_sends_flag(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        async def on_press() -> None: ...

        await plugin.listen_button_press(
            on_press,
            "Reset Counter",
            "reset_counter",
            creation_config=ExtraConfig(restore_state=False),
        )

        assert _sent_entity_payload(mock_hass)["restore_state"] is False


# ---------------------------------------------------------------------------
# restore_state composes with the other ExtraConfig fields
# ---------------------------------------------------------------------------


class TestRestoreStateComposition:
    async def test_composes_with_auto_unavailable_and_wait(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        sensor = await plugin.create_sensor(
            servent_id="derived",
            name="Derived",
            creation_config=ExtraConfig(
                restore_state=False,
                auto_unavailable=False,
                wait_for_creation=False,
            ),
        )

        payload = _sent_entity_payload(mock_hass)
        assert payload["restore_state"] is False
        # auto_unavailable opt-out still stamped on the wrapper.
        assert sensor.auto_unavailable is False
