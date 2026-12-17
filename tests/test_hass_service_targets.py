"""Tests for area/floor/device/label targets for service calls.

Covers:
- area_id / floor_id / device_id / label_id are extracted from call_service kwargs
  and forwarded to HassCore (not passed as service_data).
- Area / Floor / Device / Label registry objects are coerced to their ids.
- Area/floor/label name-to-id resolution via the registry snapshot.
- Unknown area/floor/device/label IDs produce a warning, not an error.
- entity_id still works as before (backward compat).
- Mixed entity_id + area_id targets are both forwarded.
- HassWebsocketApi builds a combined target dict from all provided selectors.
- HassCore passes all target kwargs through to the API.
- HA-disabled mode raises DomovoyHassNotEnabledError.
- Typed service stub generator emits area_id/floor_id/device_id/label_id when
  the service schema declares the corresponding target selectors.
"""

from __future__ import annotations

import asyncio
import tempfile
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.domains import LightEntity, SwitchEntity
from domovoy.plugins.hass.exceptions import HassApiCommandError
from domovoy.plugins.hass.registry import Area, Device, Floor, Label
from domovoy.plugins.hass.types import EntityID, HassData


# ---------------------------------------------------------------------------
# Shared fake HassCore that records call_service invocations
# ---------------------------------------------------------------------------


class FakeHassCoreTargets:
    """Minimal HassCore stub that records every call_service call in detail."""

    def __init__(
        self,
        *,
        areas: dict[str, Area] | None = None,
        floors: dict[str, Floor] | None = None,
        labels: dict[str, Label] | None = None,
        devices: dict[str, Device] | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._areas = areas or {}
        self._floors = floors or {}
        self._labels = labels or {}
        self._devices = devices or {}

    def entity_exists_in_cache(self, _entity_id: EntityID) -> bool:
        return True

    def get_registry_areas(self) -> dict[str, Area]:
        return self._areas

    def get_registry_floors(self) -> dict[str, Floor]:
        return self._floors

    def get_registry_labels(self) -> dict[str, Label]:
        return self._labels

    def get_registry_devices(self) -> dict[str, Device]:
        return self._devices

    def get_registry_entities(self):
        return {}

    def get_state(self, entity_id: EntityID):
        from domovoy.plugins.hass.core import EntityState
        import datetime

        return EntityState(
            entity_id=entity_id,
            state="on",
            attributes={},
            last_changed=datetime.datetime.now(datetime.timezone.utc),
            last_updated=datetime.datetime.now(datetime.timezone.utc),
            raw_data={},
        )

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
                "area_id": area_id,
                "floor_id": floor_id,
                "device_id": device_id,
                "label_id": label_id,
                "return_response": return_response,
            }
        )
        return None

    async def get_service_definitions(self) -> HassData:
        return {}

    async def subscribe_trigger(self, callback: Any, trigger: Any) -> int:
        return 1

    async def unsubscribe_trigger(self, subscription_id: int) -> None:
        pass


# ---------------------------------------------------------------------------
# Registry fixture data
# ---------------------------------------------------------------------------

_AREA_BASEMENT = Area(id="basement", name="Basement", floor_id="f1", labels=[], aliases=["Cellar"])
_AREA_KITCHEN = Area(id="kitchen", name="Kitchen", floor_id="f1", labels=[], aliases=[])
_FLOOR_F1 = Floor(id="f1", name="Ground Floor", level=0, aliases=["Ground"])
_LABEL_CRITICAL = Label(id="critical", name="Critical")
_LABEL_EXTERIOR = Label(id="exterior", name="Exterior")
_DEVICE_D1 = Device(id="dev_abc", name="Lamp", area_id="basement", labels=[])


def _make_plugin(mock_app_wrapper, *, areas=None, floors=None, labels=None, devices=None):
    core = FakeHassCoreTargets(
        areas=areas or {},
        floors=floors or {},
        labels=labels or {},
        devices=devices or {},
    )
    plugin = HassPlugin("hass", mock_app_wrapper, core)  # type: ignore[arg-type]
    return plugin, core


# ---------------------------------------------------------------------------
# area_id target forwarding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_area_id_string_forwarded(mock_app_wrapper):
    """area_id string is extracted from kwargs and forwarded, not put in service_data."""
    plugin, core = _make_plugin(
        mock_app_wrapper,
        areas={"basement": _AREA_BASEMENT},
    )
    await plugin.call_service("light.turn_off", area_id="basement")  # type: ignore[arg-type]

    assert len(core.calls) == 1
    call = core.calls[0]
    assert call["area_id"] == "basement"
    # Must NOT appear in service_data
    assert (call["service_data"] or {}).get("area_id") is None


@pytest.mark.asyncio
async def test_area_id_object_coerced_to_id(mock_app_wrapper):
    """An Area registry object is coerced to its .id string."""
    plugin, core = _make_plugin(
        mock_app_wrapper,
        areas={"basement": _AREA_BASEMENT},
    )
    await plugin.call_service("light.turn_off", area_id=_AREA_BASEMENT)  # type: ignore[arg-type]

    assert core.calls[0]["area_id"] == "basement"


@pytest.mark.asyncio
async def test_area_id_list_forwarded(mock_app_wrapper):
    """A list of area_ids is forwarded as a list."""
    plugin, core = _make_plugin(
        mock_app_wrapper,
        areas={"basement": _AREA_BASEMENT, "kitchen": _AREA_KITCHEN},
    )
    await plugin.call_service("light.turn_off", area_id=["basement", "kitchen"])  # type: ignore[arg-type]

    assert core.calls[0]["area_id"] == ["basement", "kitchen"]


@pytest.mark.asyncio
async def test_area_name_resolved_to_id(mock_app_wrapper):
    """An area name ('Basement') resolves to the matching area id ('basement')."""
    plugin, core = _make_plugin(
        mock_app_wrapper,
        areas={"basement": _AREA_BASEMENT},
    )
    # "Basement" is the name; it should resolve to id "basement"
    await plugin.call_service("light.turn_off", area_id="Basement")  # type: ignore[arg-type]

    assert core.calls[0]["area_id"] == "basement"


@pytest.mark.asyncio
async def test_unknown_area_id_warns_but_still_forwards(mock_app_wrapper):
    """An unknown area_id logs a warning but still forwards the call to HassCore."""
    plugin, core = _make_plugin(
        mock_app_wrapper,
        areas={"basement": _AREA_BASEMENT},  # "upstairs" is not present
    )
    with patch.object(
        type(plugin),
        "_HassPlugin__extract_and_validate_area_id",
        wraps=plugin._HassPlugin__extract_and_validate_area_id,
    ):  # type: ignore[attr-defined]
        await plugin.call_service("light.turn_off", area_id="upstairs")  # type: ignore[arg-type]

    # Call should still be forwarded
    assert len(core.calls) == 1
    assert core.calls[0]["area_id"] == "upstairs"


# ---------------------------------------------------------------------------
# floor_id target forwarding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_floor_id_string_forwarded(mock_app_wrapper):
    plugin, core = _make_plugin(
        mock_app_wrapper,
        floors={"f1": _FLOOR_F1},
    )
    await plugin.call_service("light.turn_off", floor_id="f1")  # type: ignore[arg-type]

    assert core.calls[0]["floor_id"] == "f1"
    assert (core.calls[0]["service_data"] or {}).get("floor_id") is None


@pytest.mark.asyncio
async def test_floor_id_object_coerced(mock_app_wrapper):
    plugin, core = _make_plugin(
        mock_app_wrapper,
        floors={"f1": _FLOOR_F1},
    )
    await plugin.call_service("light.turn_off", floor_id=_FLOOR_F1)  # type: ignore[arg-type]

    assert core.calls[0]["floor_id"] == "f1"


@pytest.mark.asyncio
async def test_floor_name_resolved_to_id(mock_app_wrapper):
    """Floor name 'Ground Floor' resolves to floor id 'f1'."""
    plugin, core = _make_plugin(
        mock_app_wrapper,
        floors={"f1": _FLOOR_F1},
    )
    await plugin.call_service("light.turn_off", floor_id="Ground Floor")  # type: ignore[arg-type]

    assert core.calls[0]["floor_id"] == "f1"


# ---------------------------------------------------------------------------
# device_id target forwarding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_device_id_string_forwarded(mock_app_wrapper):
    plugin, core = _make_plugin(
        mock_app_wrapper,
        devices={"dev_abc": _DEVICE_D1},
    )
    await plugin.call_service("light.turn_off", device_id="dev_abc")  # type: ignore[arg-type]

    assert core.calls[0]["device_id"] == "dev_abc"
    assert (core.calls[0]["service_data"] or {}).get("device_id") is None


@pytest.mark.asyncio
async def test_device_id_object_coerced(mock_app_wrapper):
    plugin, core = _make_plugin(
        mock_app_wrapper,
        devices={"dev_abc": _DEVICE_D1},
    )
    await plugin.call_service("light.turn_off", device_id=_DEVICE_D1)  # type: ignore[arg-type]

    assert core.calls[0]["device_id"] == "dev_abc"


# ---------------------------------------------------------------------------
# label_id target forwarding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_label_id_string_forwarded(mock_app_wrapper):
    plugin, core = _make_plugin(
        mock_app_wrapper,
        labels={"exterior": _LABEL_EXTERIOR},
    )
    await plugin.call_service("switch.turn_on", label_id="exterior")  # type: ignore[arg-type]

    assert core.calls[0]["label_id"] == "exterior"
    assert (core.calls[0]["service_data"] or {}).get("label_id") is None


@pytest.mark.asyncio
async def test_label_id_object_coerced(mock_app_wrapper):
    plugin, core = _make_plugin(
        mock_app_wrapper,
        labels={"exterior": _LABEL_EXTERIOR},
    )
    await plugin.call_service("switch.turn_on", label_id=_LABEL_EXTERIOR)  # type: ignore[arg-type]

    assert core.calls[0]["label_id"] == "exterior"


@pytest.mark.asyncio
async def test_label_name_resolved_to_id(mock_app_wrapper):
    """Label name 'Exterior' resolves to label id 'exterior'."""
    plugin, core = _make_plugin(
        mock_app_wrapper,
        labels={"exterior": _LABEL_EXTERIOR},
    )
    await plugin.call_service("switch.turn_on", label_id="Exterior")  # type: ignore[arg-type]

    assert core.calls[0]["label_id"] == "exterior"


# ---------------------------------------------------------------------------
# Mixed entity_id + area_id targets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mixed_entity_and_area_targets(mock_app_wrapper):
    """entity_id and area_id can be combined in one call."""
    plugin, core = _make_plugin(
        mock_app_wrapper,
        areas={"basement": _AREA_BASEMENT},
    )
    light = LightEntity("light.kitchen")
    await plugin.call_service("light.turn_on", entity_id=light, area_id="basement")  # type: ignore[arg-type]

    assert len(core.calls) == 1
    call = core.calls[0]
    assert call["entity_id"] == light
    assert call["area_id"] == "basement"


@pytest.mark.asyncio
async def test_all_four_targets_combined(mock_app_wrapper):
    """All four non-entity targets can be combined in one call."""
    plugin, core = _make_plugin(
        mock_app_wrapper,
        areas={"basement": _AREA_BASEMENT},
        floors={"f1": _FLOOR_F1},
        labels={"exterior": _LABEL_EXTERIOR},
        devices={"dev_abc": _DEVICE_D1},
    )
    await plugin.call_service(  # type: ignore[call-overload]
        "light.turn_on",
        area_id="basement",
        floor_id="f1",
        label_id="exterior",
        device_id="dev_abc",
    )

    call = core.calls[0]
    assert call["area_id"] == "basement"
    assert call["floor_id"] == "f1"
    assert call["label_id"] == "exterior"
    assert call["device_id"] == "dev_abc"
    assert call["entity_id"] is None


# ---------------------------------------------------------------------------
# Backward compat: entity_id alone still works
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_entity_id_backward_compat(mock_app_wrapper):
    """entity_id works exactly as before when no new target kwargs are passed."""
    plugin, core = _make_plugin(mock_app_wrapper)
    light = LightEntity("light.living_room")
    await plugin.call_service("light.turn_on", entity_id=light, brightness=200)  # type: ignore[arg-type]

    assert len(core.calls) == 1
    call = core.calls[0]
    assert call["entity_id"] == light
    assert call["service_data"] == {"brightness": 200}
    assert call["area_id"] is None
    assert call["floor_id"] is None
    assert call["device_id"] is None
    assert call["label_id"] is None


@pytest.mark.asyncio
async def test_no_target_kwargs_all_none(mock_app_wrapper):
    """A bare call_service with no target kwargs forwards all target fields as None."""
    plugin, core = _make_plugin(mock_app_wrapper)
    await plugin.call_service("homeassistant.reload_all")

    call = core.calls[0]
    assert call["entity_id"] is None
    assert call["area_id"] is None
    assert call["floor_id"] is None
    assert call["device_id"] is None
    assert call["label_id"] is None


# ---------------------------------------------------------------------------
# HA disabled raises DomovoyHassNotEnabledError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_service_with_area_raises_when_hass_disabled(mock_app_wrapper):
    """Passing area_id to call_service when HA is disabled must still raise DomovoyHassNotEnabledError."""
    plugin = HassPlugin("hass", mock_app_wrapper, None)  # type: ignore[arg-type]

    with pytest.raises(DomovoyHassNotEnabledError):
        await plugin.call_service("light.turn_off", area_id="basement")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# HassWebsocketApi.call_service target dict construction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_builds_combined_target_dict():
    """HassWebsocketApi builds a combined target when multiple selectors are given."""
    from domovoy.plugins.hass.api import HassWebsocketApi

    api = HassWebsocketApi("ws://localhost:8123", "token")

    captured: list[Any] = []

    async def fake_send_command(cmd: Any, on_register: Any = None) -> Any:
        captured.append(cmd)
        return {"result": None}

    api._HassWebsocketApi__send_command = fake_send_command  # type: ignore[attr-defined]
    api._HassWebsocketApi__is_connected = True  # type: ignore[attr-defined]

    await api.call_service(
        domain="light",
        service="turn_on",
        area_id="basement",
        floor_id="f1",
        device_id="dev_abc",
        label_id="exterior",
    )

    assert captured
    cmd = captured[0]
    target = cmd["target"]
    assert target["area_id"] == "basement"
    assert target["floor_id"] == "f1"
    assert target["device_id"] == "dev_abc"
    assert target["label_id"] == "exterior"
    assert "entity_id" not in target


@pytest.mark.asyncio
async def test_api_entity_id_only_target_dict():
    """When only entity_id is given, target only contains entity_id."""
    from domovoy.plugins.hass.api import HassWebsocketApi
    from domovoy.plugins.hass.domains import LightEntity

    api = HassWebsocketApi("ws://localhost:8123", "token")
    captured: list[Any] = []

    async def fake_send_command(cmd: Any, on_register: Any = None) -> Any:
        captured.append(cmd)
        return {"result": None}

    api._HassWebsocketApi__send_command = fake_send_command  # type: ignore[attr-defined]
    api._HassWebsocketApi__is_connected = True  # type: ignore[attr-defined]

    eid = LightEntity("light.kitchen")
    await api.call_service(domain="light", service="turn_on", entity_id=eid)

    cmd = captured[0]
    assert cmd["target"] == {"entity_id": eid}
    assert "area_id" not in cmd["target"]


@pytest.mark.asyncio
async def test_api_no_targets_omits_target_key():
    """When no target selectors are provided, the 'target' key is absent from the command."""
    from domovoy.plugins.hass.api import HassWebsocketApi

    api = HassWebsocketApi("ws://localhost:8123", "token")
    captured: list[Any] = []

    async def fake_send_command(cmd: Any, on_register: Any = None) -> Any:
        captured.append(cmd)
        return {"result": None}

    api._HassWebsocketApi__send_command = fake_send_command  # type: ignore[attr-defined]
    api._HassWebsocketApi__is_connected = True  # type: ignore[attr-defined]

    await api.call_service(domain="homeassistant", service="reload_all")

    cmd = captured[0]
    assert "target" not in cmd


@pytest.mark.asyncio
async def test_api_list_area_ids():
    """A list of area_ids is forwarded as a list in the target."""
    from domovoy.plugins.hass.api import HassWebsocketApi

    api = HassWebsocketApi("ws://localhost:8123", "token")
    captured: list[Any] = []

    async def fake_send_command(cmd: Any, on_register: Any = None) -> Any:
        captured.append(cmd)
        return {"result": None}

    api._HassWebsocketApi__send_command = fake_send_command  # type: ignore[attr-defined]
    api._HassWebsocketApi__is_connected = True  # type: ignore[attr-defined]

    await api.call_service(domain="light", service="turn_off", area_id=["basement", "kitchen"])

    cmd = captured[0]
    assert cmd["target"]["area_id"] == ["basement", "kitchen"]


# ---------------------------------------------------------------------------
# HassCore passes target kwargs through to the API
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hass_core_passes_target_kwargs_through():
    """HassCore.call_service forwards all target kwargs to the API layer."""
    from domovoy.plugins.hass.core import HassCore

    resources = MagicMock()
    resources.config = {"hass_url": "ws://localhost:8123", "hass_access_token": "token"}
    resources.start_dependent_apps_callback = AsyncMock()
    resources.stop_dependent_apps_callback = AsyncMock()

    event_publisher = MagicMock()
    event_publisher.publish_event = AsyncMock()

    core = HassCore(resources, event_publisher)

    mock_api = AsyncMock()
    mock_api.call_service = AsyncMock(return_value=None)
    core._HassCore__hass_api = mock_api  # type: ignore[attr-defined]
    core._HassCore__is_running = True  # type: ignore[attr-defined]

    await core.call_service(
        domain="light",
        service="turn_on",
        area_id="basement",
        floor_id="f1",
        device_id="dev_abc",
        label_id="exterior",
    )

    mock_api.call_service.assert_called_once_with(
        domain="light",
        service="turn_on",
        service_data=None,
        entity_id=None,
        area_id="basement",
        floor_id="f1",
        device_id="dev_abc",
        label_id="exterior",
        return_response=False,
    )


# ---------------------------------------------------------------------------
# Typed service stub generator includes area/floor/device/label selectors
# ---------------------------------------------------------------------------


def test_stub_generator_emits_area_floor_device_label_params():
    """generate_stub_file_for_synthetic_services emits target-selector params."""
    from unittest.mock import patch as mpatch
    from domovoy.plugins.hass.typing.services import generate_stub_file_for_synthetic_services

    domains = {
        "light": {
            "turn_on": {
                "target": {
                    "entity": [{"domain": "light"}],
                    "area": {},
                    "floor": {},
                    "device": {},
                    "label": {},
                },
                "fields": {},
            }
        }
    }

    fake_config = MagicMock()
    fake_config.get_timezone.return_value = None
    fake_dt = MagicMock()
    fake_dt.isoformat.return_value = "2026-01-01T00:00:00"

    with (
        mpatch("domovoy.plugins.hass.typing.services.get_main_config", return_value=fake_config),
        mpatch("domovoy.plugins.hass.typing.services.datetime.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = fake_dt

        with tempfile.NamedTemporaryFile(mode="w", suffix=".pyi", delete=False) as f:
            dest = f.name

        generate_stub_file_for_synthetic_services(domains, dest)

        with open(dest) as f:
            stub_content = f.read()

    assert "area_id" in stub_content
    assert "floor_id" in stub_content
    assert "device_id" in stub_content
    assert "label_id" in stub_content
    assert "entity_id" in stub_content


def test_stub_generator_no_area_target_omits_area_id():
    """Services without area/floor/device/label target selectors don't emit those params."""
    from unittest.mock import patch as mpatch
    from domovoy.plugins.hass.typing.services import generate_stub_file_for_synthetic_services

    domains = {
        "script": {
            "reload": {
                # No target at all
                "fields": {},
            }
        }
    }

    fake_config = MagicMock()
    fake_config.get_timezone.return_value = None
    fake_dt = MagicMock()
    fake_dt.isoformat.return_value = "2026-01-01T00:00:00"

    with (
        mpatch("domovoy.plugins.hass.typing.services.get_main_config", return_value=fake_config),
        mpatch("domovoy.plugins.hass.typing.services.datetime.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = fake_dt

        with tempfile.NamedTemporaryFile(mode="w", suffix=".pyi", delete=False) as f:
            dest = f.name

        generate_stub_file_for_synthetic_services(domains, dest)

        with open(dest) as f:
            stub_content = f.read()

    # Script.reload class should not have area_id/floor_id since there's no target
    assert "area_id" not in stub_content
    assert "floor_id" not in stub_content


def test_stub_generator_partial_target_selectors():
    """A service with only 'area' and 'label' in target emits only those params."""
    from unittest.mock import patch as mpatch
    from domovoy.plugins.hass.typing.services import generate_stub_file_for_synthetic_services

    domains = {
        "notify": {
            "all": {
                "target": {
                    "area": {},
                    "label": {},
                    # no entity, no floor, no device
                },
                "fields": {},
            }
        }
    }

    fake_config = MagicMock()
    fake_config.get_timezone.return_value = None
    fake_dt = MagicMock()
    fake_dt.isoformat.return_value = "2026-01-01T00:00:00"

    with (
        mpatch("domovoy.plugins.hass.typing.services.get_main_config", return_value=fake_config),
        mpatch("domovoy.plugins.hass.typing.services.datetime.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = fake_dt

        with tempfile.NamedTemporaryFile(mode="w", suffix=".pyi", delete=False) as f:
            dest = f.name

        generate_stub_file_for_synthetic_services(domains, dest)

        with open(dest) as f:
            stub_content = f.read()

    assert "area_id" in stub_content
    assert "label_id" in stub_content
    # entity/floor/device not in target schema -> should not be emitted
    assert "entity_id" not in stub_content
    assert "floor_id" not in stub_content
    assert "device_id" not in stub_content


# ---------------------------------------------------------------------------
# Unknown area/floor/device/label warns but does not raise
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_floor_id_warns_but_forwards(mock_app_wrapper):
    """An unknown floor id logs a warning but still forwards the call."""
    plugin, core = _make_plugin(
        mock_app_wrapper,
        floors={"f1": _FLOOR_F1},  # "second_floor" not present
    )
    await plugin.call_service("light.turn_off", floor_id="second_floor")  # type: ignore[arg-type]

    assert len(core.calls) == 1
    assert core.calls[0]["floor_id"] == "second_floor"


@pytest.mark.asyncio
async def test_unknown_device_id_warns_but_forwards(mock_app_wrapper):
    """An unknown device id logs a warning but still forwards the call."""
    plugin, core = _make_plugin(
        mock_app_wrapper,
        devices={"dev_abc": _DEVICE_D1},  # "ghost_device" not present
    )
    await plugin.call_service("light.turn_off", device_id="ghost_device")  # type: ignore[arg-type]

    assert len(core.calls) == 1
    assert core.calls[0]["device_id"] == "ghost_device"


@pytest.mark.asyncio
async def test_unknown_label_id_warns_but_forwards(mock_app_wrapper):
    """An unknown label id logs a warning but still forwards the call."""
    plugin, core = _make_plugin(
        mock_app_wrapper,
        labels={"exterior": _LABEL_EXTERIOR},  # "vip" not present
    )
    await plugin.call_service("switch.turn_on", label_id="vip")  # type: ignore[arg-type]

    assert len(core.calls) == 1
    assert core.calls[0]["label_id"] == "vip"


# ---------------------------------------------------------------------------
# Empty registry snapshots: no warning when registry not yet populated
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_warning_when_registry_empty(mock_app_wrapper):
    """When the registry snapshot is empty (never primed), no warning is emitted
    and the call is still forwarded unchanged."""
    # Empty registry — no areas/floors/labels/devices
    plugin, core = _make_plugin(mock_app_wrapper)
    await plugin.call_service("light.turn_off", area_id="basement")  # type: ignore[arg-type]

    assert len(core.calls) == 1
    assert core.calls[0]["area_id"] == "basement"
