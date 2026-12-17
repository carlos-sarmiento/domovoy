"""Tests for HA core config awareness (location, units, version).

Covers:
- Parsing HA ``get_config`` WS responses into a typed HaCoreConfig
- Caching + priming the config in HassCore (mocked WS api)
- Refresh on the ``core_config_updated`` event path
- Refresh failures keeping the last good snapshot
- HA-disabled mode raising DomovoyHassNotEnabledError from the plugin
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.config import HaCoreConfig
from domovoy.plugins.hass.core import HassCore
from domovoy.plugins.hass.exceptions import HassApiCommandError, HassApiConnectionError


def make_core() -> tuple[HassCore, AsyncMock, MagicMock]:
    """Build a HassCore with a mock api and mock resources."""
    resources = MagicMock()
    resources.config = {"hass_url": "ws://localhost:8123", "hass_access_token": "token"}
    resources.start_dependent_apps_callback = AsyncMock()
    resources.stop_dependent_apps_callback = AsyncMock()

    event_publisher = MagicMock()
    event_publisher.publish_event = AsyncMock()

    core = HassCore(resources, event_publisher)

    mock_api = AsyncMock()
    mock_api.stop = MagicMock()
    mock_api.is_connected = MagicMock(return_value=True)
    core._HassCore__hass_api = mock_api  # type: ignore[attr-defined]
    core._HassCore__is_running = True  # type: ignore[attr-defined]

    return core, mock_api, resources


def make_ha_config_response() -> dict[str, Any]:
    """Build a realistic HA get_config WS response."""
    return {
        "latitude": 37.7749,
        "longitude": -122.4194,
        "elevation": 10,
        "unit_system": "metric",
        "time_zone": "America/Los_Angeles",
        "version": "2025.1.0",
        "location_name": "Home",
        "currency": "USD",
        "country": "US",
        "language": "en",
    }


def make_command_error() -> HassApiCommandError:
    return HassApiCommandError(
        command_id=1,
        code=5,
        message="Unknown command",
        full_response={"type": "result", "success": False, "error": {"code": 5}},
        original_command={"type": "get_config"},
    )


async def refresh(core: HassCore) -> None:
    await core._HassCore__refresh_ha_core_config()  # type: ignore[attr-defined]  # noqa: SLF001


# --- Parsing ---


def test_parse_ha_config_response() -> None:
    response = make_ha_config_response()
    config = HaCoreConfig.from_dict(response)

    assert config.latitude == 37.7749
    assert config.longitude == -122.4194
    assert config.elevation == 10
    assert config.unit_system == "metric"
    assert config.time_zone == "America/Los_Angeles"
    assert config.version == "2025.1.0"
    assert config.location_name == "Home"
    assert config.currency == "USD"
    assert config.country == "US"
    assert config.language == "en"
    assert config.raw == response


def test_ha_config_defaults_for_missing_fields() -> None:
    """Optional fields default to None; required fields have conservative defaults."""
    config = HaCoreConfig.from_dict({"version": "2025.1.0"})

    assert config.latitude == 0.0
    assert config.longitude == 0.0
    assert config.elevation == 0
    assert config.unit_system == "metric"
    assert config.time_zone == "UTC"
    assert config.location_name is None
    assert config.currency is None
    assert config.country is None
    assert config.language is None


def test_parse_dict_unit_system_metric() -> None:
    """Modern HA serializes unit_system as a per-quantity dict; normalize to a string."""
    response = make_ha_config_response()
    response["unit_system"] = {"length": "km", "mass": "g", "temperature": "°C", "volume": "L"}

    assert HaCoreConfig.from_dict(response).unit_system == "metric"


def test_parse_dict_unit_system_us_customary() -> None:
    response = make_ha_config_response()
    response["unit_system"] = {"length": "mi", "mass": "lb", "temperature": "°F", "volume": "gal"}

    assert HaCoreConfig.from_dict(response).unit_system == "us_customary"


def test_parse_string_unit_system_passthrough() -> None:
    response = make_ha_config_response()
    response["unit_system"] = "us_customary"

    assert HaCoreConfig.from_dict(response).unit_system == "us_customary"


def test_ha_config_is_frozen() -> None:
    config = HaCoreConfig.from_dict(make_ha_config_response())

    with pytest.raises(AttributeError):
        config.version = "2025.2.0"  # type: ignore[misc]


# --- Caching in HassCore ---


@pytest.mark.asyncio
async def test_refresh_fetches_and_caches_config() -> None:
    core, mock_api, _ = make_core()
    mock_api.get_config.return_value = make_ha_config_response()

    await refresh(core)

    mock_api.get_config.assert_awaited_once()
    config = core.get_ha_core_config()
    assert config.latitude == 37.7749
    assert config.version == "2025.1.0"


@pytest.mark.asyncio
async def test_get_ha_core_config_default_when_never_fetched() -> None:
    core, _, _ = make_core()

    config = core.get_ha_core_config()

    assert config.latitude == 0.0
    assert config.longitude == 0.0
    assert config.unit_system == "metric"
    assert config.time_zone == "UTC"
    assert config.version == "unknown"


@pytest.mark.asyncio
async def test_cached_read_does_not_hit_network() -> None:
    core, mock_api, _ = make_core()
    mock_api.get_config.return_value = make_ha_config_response()
    await refresh(core)

    core.get_ha_core_config()
    core.get_ha_core_config()

    mock_api.get_config.assert_awaited_once()


# --- Refresh on core_config_updated event ---


@pytest.mark.asyncio
async def test_core_config_updated_event_triggers_refresh() -> None:
    core, mock_api, _ = make_core()
    mock_api.get_config.return_value = make_ha_config_response()
    await refresh(core)

    updated = make_ha_config_response()
    updated["time_zone"] = "Europe/Madrid"
    updated["version"] = "2025.2.0"
    mock_api.get_config.return_value = updated

    # Drive the event through the same callback the firehose subscription uses.
    await core._HassCore__all_events_callback("core_config_updated", {})  # type: ignore[attr-defined]  # noqa: SLF001
    # The refresh runs out-of-band via run_and_forget_task; yield to let it finish.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    config = core.get_ha_core_config()
    assert config.time_zone == "Europe/Madrid"
    assert config.version == "2025.2.0"


@pytest.mark.asyncio
async def test_unrelated_event_does_not_refresh() -> None:
    core, mock_api, _ = make_core()
    mock_api.get_config.return_value = make_ha_config_response()
    await refresh(core)
    mock_api.get_config.reset_mock()

    await core._HassCore__all_events_callback("some_other_event", {})  # type: ignore[attr-defined]  # noqa: SLF001
    await asyncio.sleep(0)

    mock_api.get_config.assert_not_awaited()


# --- Refresh failures keep the last good snapshot ---


@pytest.mark.asyncio
async def test_refresh_keeps_old_config_on_connection_error() -> None:
    core, mock_api, _ = make_core()
    mock_api.get_config.return_value = make_ha_config_response()
    await refresh(core)

    mock_api.get_config.side_effect = HassApiConnectionError("Connection dropped")
    await refresh(core)  # must not raise

    assert core.get_ha_core_config().version == "2025.1.0"


@pytest.mark.asyncio
async def test_refresh_keeps_old_config_on_command_error() -> None:
    core, mock_api, _ = make_core()
    mock_api.get_config.return_value = make_ha_config_response()
    await refresh(core)

    mock_api.get_config.side_effect = make_command_error()
    await refresh(core)  # must not raise

    assert core.get_ha_core_config().version == "2025.1.0"


@pytest.mark.asyncio
async def test_initial_refresh_failure_yields_default_config() -> None:
    core, mock_api, _ = make_core()
    mock_api.get_config.side_effect = HassApiConnectionError("Connection dropped")

    await refresh(core)  # must not raise

    assert core.get_ha_core_config().version == "unknown"


# --- Plugin API ---


@pytest.mark.asyncio
async def test_hass_plugin_get_ha_config_when_enabled() -> None:
    core, mock_api, _ = make_core()
    mock_api.get_config.return_value = make_ha_config_response()
    await refresh(core)

    plugin = HassPlugin(name="test", wrapper=MagicMock(), hass_core=core)

    config = plugin.get_ha_config()
    assert config.latitude == 37.7749
    assert config.version == "2025.1.0"


def test_hass_plugin_get_ha_config_when_disabled() -> None:
    plugin = HassPlugin(name="test", wrapper=MagicMock(), hass_core=None)

    with pytest.raises(DomovoyHassNotEnabledError):
        plugin.get_ha_config()
