"""Tests for ``servent_id`` rename/migration preserving history.

The ``previous_servent_ids`` declaration lives on ``ExtraConfig``. It is a
DECLARATIVE, IDEMPOTENT hint that asks the ServEnts component to migrate the
Home Assistant entity-registry unique_id (and with it the entity's history)
instead of orphaning the old entity. Wire contract:

- ``previous_servent_ids=["old"]`` -> ``previous_servent_ids: ["<app>-old"]``
  is present in the ``servents.create_entity`` payload, each id prefixed with
  the app name EXACTLY like the live ``servent_id`` so the component can rebuild
  the old unique_id (``sensor-<app>-old``).
- Default / ``None`` / ``[]`` -> the key is ABSENT from the payload (absence
  means "no migration", so older components see no change).

The Domovoy side never performs the migration and is never destructive: it only
declares the previous id(s) on the wire. Idempotence and the both-ids-present
refusal are the component's responsibility.
"""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from domovoy.core.app_infra import AppStatus
from domovoy.plugins.servents import ExtraConfig, ServentsPlugin
from servents.data_model.entity_configs import DeviceConfig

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


class TestExtraConfigPreviousServentIds:
    def test_default_is_none(self) -> None:
        assert ExtraConfig().previous_servent_ids is None

    def test_explicit_list(self) -> None:
        assert ExtraConfig(previous_servent_ids=["old"]).previous_servent_ids == ["old"]


# ---------------------------------------------------------------------------
# Wire contract: present + prefixed when set, absent when None/empty
# ---------------------------------------------------------------------------


class TestMigrationWireContract:
    async def test_sensor_default_omits_key(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_sensor(servent_id="temp", name="Temperature")

        assert "previous_servent_ids" not in _sent_entity_payload(mock_hass)

    async def test_sensor_none_omits_key(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_sensor(
            servent_id="temp",
            name="Temperature",
            creation_config=ExtraConfig(previous_servent_ids=None),
        )

        assert "previous_servent_ids" not in _sent_entity_payload(mock_hass)

    async def test_sensor_empty_list_omits_key(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_sensor(
            servent_id="temp",
            name="Temperature",
            creation_config=ExtraConfig(previous_servent_ids=[]),
        )

        assert "previous_servent_ids" not in _sent_entity_payload(mock_hass)

    async def test_sensor_single_previous_id_is_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_sensor(
            servent_id="hvac_temperature",
            name="HVAC Temperature",
            creation_config=ExtraConfig(previous_servent_ids=["temp"]),
        )

        payload = _sent_entity_payload(mock_hass)
        # Prefixed EXACTLY like the live servent_id.
        assert payload["servent_id"] == "test_app-hvac_temperature"
        assert payload["previous_servent_ids"] == ["test_app-temp"]

    async def test_sensor_multiple_previous_ids_all_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_sensor(
            servent_id="hvac_temperature",
            name="HVAC Temperature",
            creation_config=ExtraConfig(previous_servent_ids=["temp", "old_temp"]),
        )

        payload = _sent_entity_payload(mock_hass)
        assert payload["previous_servent_ids"] == ["test_app-temp", "test_app-old_temp"]

    async def test_switch_previous_id_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_switch(
            servent_id="pump",
            name="Pump",
            creation_config=ExtraConfig(previous_servent_ids=["old_pump"]),
        )

        assert _sent_entity_payload(mock_hass)["previous_servent_ids"] == ["test_app-old_pump"]

    async def test_number_previous_id_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_number(
            servent_id="target",
            name="Target",
            mode="slider",
            creation_config=ExtraConfig(previous_servent_ids=["old_target"]),
        )

        assert _sent_entity_payload(mock_hass)["previous_servent_ids"] == ["test_app-old_target"]

    async def test_select_previous_id_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_select(
            servent_id="mode",
            name="Mode",
            options=["a", "b"],
            creation_config=ExtraConfig(previous_servent_ids=["old_mode"]),
        )

        assert _sent_entity_payload(mock_hass)["previous_servent_ids"] == ["test_app-old_mode"]

    async def test_text_previous_id_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_text(
            servent_id="msg",
            name="Message",
            creation_config=ExtraConfig(previous_servent_ids=["old_msg"]),
        )

        assert _sent_entity_payload(mock_hass)["previous_servent_ids"] == ["test_app-old_msg"]

    async def test_binary_sensor_previous_id_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_binary_sensor(
            servent_id="motion",
            name="Motion",
            creation_config=ExtraConfig(previous_servent_ids=["old_motion"]),
        )

        assert _sent_entity_payload(mock_hass)["previous_servent_ids"] == ["test_app-old_motion"]

    async def test_date_previous_id_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_date(
            servent_id="vacation_end",
            name="Vacation End",
            creation_config=ExtraConfig(previous_servent_ids=["old_vacation"]),
        )

        assert _sent_entity_payload(mock_hass)["previous_servent_ids"] == ["test_app-old_vacation"]

    async def test_time_previous_id_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_time(
            servent_id="wake",
            name="Wake",
            creation_config=ExtraConfig(previous_servent_ids=["old_wake"]),
        )

        assert _sent_entity_payload(mock_hass)["previous_servent_ids"] == ["test_app-old_wake"]

    async def test_datetime_previous_id_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_datetime(
            servent_id="last_run",
            name="Last Run",
            creation_config=ExtraConfig(previous_servent_ids=["old_last_run"]),
        )

        assert _sent_entity_payload(mock_hass)["previous_servent_ids"] == ["test_app-old_last_run"]

    async def test_event_previous_id_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        await plugin.create_event(
            servent_id="doorbell",
            name="Doorbell",
            event_types=["pressed"],
            creation_config=ExtraConfig(previous_servent_ids=["old_doorbell"]),
        )

        assert _sent_entity_payload(mock_hass)["previous_servent_ids"] == ["test_app-old_doorbell"]

    async def test_light_previous_id_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        async def on_command(command: Any) -> None: ...

        await plugin.create_light(
            servent_id="lamp",
            name="Lamp",
            on_command=on_command,
            creation_config=ExtraConfig(previous_servent_ids=["old_lamp"]),
        )

        assert _sent_entity_payload(mock_hass)["previous_servent_ids"] == ["test_app-old_lamp"]

    async def test_climate_previous_id_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        async def on_command(command: Any) -> None: ...

        await plugin.create_climate(
            servent_id="office_heat",
            name="Office Heater",
            on_command=on_command,
            hvac_modes=["off", "heat"],
            creation_config=ExtraConfig(previous_servent_ids=["old_office_heat"]),
        )

        assert _sent_entity_payload(mock_hass)["previous_servent_ids"] == ["test_app-old_office_heat"]

    async def test_lock_previous_id_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        async def on_command(command: Any) -> None: ...

        await plugin.create_lock(
            servent_id="gate",
            name="Gate",
            on_command=on_command,
            creation_config=ExtraConfig(previous_servent_ids=["old_gate"]),
        )

        assert _sent_entity_payload(mock_hass)["previous_servent_ids"] == ["test_app-old_gate"]

    async def test_button_via_listen_button_press_previous_id_prefixed(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        async def on_press() -> None: ...

        await plugin.listen_button_press(
            on_press,
            "Reset Counter",
            "reset_counter",
            creation_config=ExtraConfig(previous_servent_ids=["old_reset"]),
        )

        # Button servent_id is the fully-qualified event name (<app>.<event>);
        # the previous id is prefixed the same way as any other servent_id.
        assert _sent_entity_payload(mock_hass)["previous_servent_ids"] == ["test_app-old_reset"]


# ---------------------------------------------------------------------------
# Global-device prefixing: previous ids follow the SAME global-* rule
# ---------------------------------------------------------------------------


class TestMigrationGlobalPrefixing:
    async def test_global_device_previous_id_uses_global_prefix(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        global_device = DeviceConfig(
            device_id="shared",
            name="Shared",
            is_global=True,
            app_name="shared_app",
        )

        await plugin.create_sensor(
            servent_id="new_metric",
            name="New Metric",
            creation_config=ExtraConfig(
                device_config=global_device,
                previous_servent_ids=["old_metric"],
            ),
        )

        payload = _sent_entity_payload(mock_hass)
        # Live id and previous id BOTH get the global-<app_name>- prefix.
        assert payload["servent_id"] == "global-shared_app-new_metric"
        assert payload["previous_servent_ids"] == ["global-shared_app-old_metric"]


# ---------------------------------------------------------------------------
# Composition with the other ExtraConfig fields
# ---------------------------------------------------------------------------


class TestMigrationComposition:
    async def test_composes_with_restore_state_and_auto_unavailable(self) -> None:
        plugin, mock_hass = _make_servents_plugin()

        sensor = await plugin.create_sensor(
            servent_id="hvac_temperature",
            name="HVAC Temperature",
            creation_config=ExtraConfig(
                previous_servent_ids=["temp"],
                restore_state=False,
                auto_unavailable=False,
                wait_for_creation=False,
            ),
        )

        payload = _sent_entity_payload(mock_hass)
        assert payload["previous_servent_ids"] == ["test_app-temp"]
        # Other staged flags still ride the same payload / wrapper.
        assert payload["restore_state"] is False
        assert sensor.auto_unavailable is False
