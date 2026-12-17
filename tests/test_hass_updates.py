"""Tests for Supervisor / add-on and update awareness.

Covers:
- UpdatesHelper.pending() returning only update entities with state "on" or
  differing installed/latest versions.
- UpdatesHelper.all() returning all update.* entities.
- Filtering: non-update entities (sensor.*, binary_sensor.*) are ignored.
- HA-disabled (hass_core=None) raises DomovoyHassNotEnabledError.
- SupervisorHelper.is_available() probes for update.home_assistant_supervisor.
- SupervisorHelper.restart_addon() calls hassio.addon_restart.
- SupervisorHelper maps "not found" service errors to HassSupervisorNotAvailableError.
- HA-disabled raises DomovoyHassNotEnabledError from SupervisorHelper.
"""

from __future__ import annotations

import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.plugins.hass.exceptions import HassApiCommandError
from domovoy.plugins.hass.updates import (
    HassSupervisorNotAvailableError,
    SupervisorHelper,
    UpdateInfo,
    UpdatesHelper,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _entity_state(entity_id: str, state: str, attributes: dict[str, Any] | None = None) -> MagicMock:
    """Build a minimal EntityState-like mock."""
    es = MagicMock()
    es.entity_id = entity_id
    es.state = state
    es.attributes = attributes or {}
    return es


def _make_hass_core(entities: list[MagicMock]) -> MagicMock:
    """Build a minimal HassCore-like mock."""
    core = MagicMock()
    core.get_all_entities = MagicMock(return_value=entities)
    return core


def _make_command_error(message: str = "unknown service") -> HassApiCommandError:
    return HassApiCommandError(
        command_id=1,
        code=12,
        message=message,
        full_response={"type": "result", "success": False, "error": {"code": 12, "message": message}},
        original_command={"type": "call_service", "domain": "hassio"},
    )


# ---------------------------------------------------------------------------
# UpdatesHelper — pending()
# ---------------------------------------------------------------------------


def test_pending_returns_update_with_state_on() -> None:
    """State 'on' entity is returned as pending."""
    entities = [
        _entity_state(
            "update.home_assistant_core",
            "on",
            {"installed_version": "2024.1.0", "latest_version": "2024.2.0", "title": "HA Core"},
        ),
    ]
    helper = UpdatesHelper(_make_hass_core(entities))
    result = helper.pending()
    assert len(result) == 1
    assert result[0] == UpdateInfo(
        entity_id="update.home_assistant_core",
        title="HA Core",
        installed_version="2024.1.0",
        latest_version="2024.2.0",
    )


def test_pending_excludes_update_state_off() -> None:
    """State 'off' entity (no pending update) is excluded."""
    entities = [
        _entity_state(
            "update.home_assistant_core",
            "off",
            {"installed_version": "2024.2.0", "latest_version": "2024.2.0", "title": "HA Core"},
        ),
    ]
    helper = UpdatesHelper(_make_hass_core(entities))
    assert helper.pending() == []


def test_pending_returns_update_when_versions_differ() -> None:
    """Entity with state != 'on' but differing versions is still returned."""
    entities = [
        _entity_state(
            "update.zigbee2mqtt",
            "unknown",
            {"installed_version": "1.30.0", "latest_version": "1.31.0", "title": "Zigbee2MQTT"},
        ),
    ]
    helper = UpdatesHelper(_make_hass_core(entities))
    result = helper.pending()
    assert len(result) == 1
    assert result[0].entity_id == "update.zigbee2mqtt"
    assert result[0].installed_version == "1.30.0"
    assert result[0].latest_version == "1.31.0"


def test_pending_excludes_when_versions_match() -> None:
    """Entity with matching versions is excluded even if state is not 'off'."""
    entities = [
        _entity_state(
            "update.my_addon",
            "unknown",
            {"installed_version": "1.0.0", "latest_version": "1.0.0", "title": "My Addon"},
        ),
    ]
    helper = UpdatesHelper(_make_hass_core(entities))
    assert helper.pending() == []


def test_pending_skips_non_update_entities() -> None:
    """Entities outside the update.* domain are ignored."""
    entities = [
        _entity_state("sensor.temperature", "22.5", {}),
        _entity_state("binary_sensor.motion", "on", {}),
        _entity_state(
            "update.home_assistant_core",
            "on",
            {"installed_version": "2024.1.0", "latest_version": "2024.2.0", "title": "HA Core"},
        ),
    ]
    helper = UpdatesHelper(_make_hass_core(entities))
    result = helper.pending()
    assert len(result) == 1
    assert result[0].entity_id == "update.home_assistant_core"


def test_pending_multiple_updates() -> None:
    """Multiple pending updates are all returned."""
    entities = [
        _entity_state(
            "update.home_assistant_core",
            "on",
            {"installed_version": "2024.1.0", "latest_version": "2024.2.0", "title": "HA Core"},
        ),
        _entity_state(
            "update.zigbee2mqtt",
            "on",
            {"installed_version": "1.30.0", "latest_version": "1.31.0", "title": "Zigbee2MQTT"},
        ),
        _entity_state(
            "update.esphome",
            "off",
            {"installed_version": "2024.1.0", "latest_version": "2024.1.0", "title": "ESPHome"},
        ),
    ]
    helper = UpdatesHelper(_make_hass_core(entities))
    result = helper.pending()
    assert len(result) == 2
    entity_ids = [r.entity_id for r in result]
    assert "update.home_assistant_core" in entity_ids
    assert "update.zigbee2mqtt" in entity_ids


def test_pending_none_versions_no_crash() -> None:
    """Missing version attributes do not crash; entity is excluded if both None."""
    entities = [
        _entity_state(
            "update.mystery",
            "off",
            {},  # no installed/latest version attributes
        ),
    ]
    helper = UpdatesHelper(_make_hass_core(entities))
    result = helper.pending()
    assert result == []


def test_pending_state_on_with_none_versions() -> None:
    """State 'on' without version attributes is still included (state wins)."""
    entities = [
        _entity_state("update.mysterious_addon", "on", {}),
    ]
    helper = UpdatesHelper(_make_hass_core(entities))
    result = helper.pending()
    assert len(result) == 1
    assert result[0].entity_id == "update.mysterious_addon"
    assert result[0].installed_version is None
    assert result[0].latest_version is None


# ---------------------------------------------------------------------------
# UpdatesHelper — all()
# ---------------------------------------------------------------------------


def test_all_returns_all_update_entities() -> None:
    """all() returns every update.* entity regardless of update state."""
    entities = [
        _entity_state(
            "update.home_assistant_core",
            "on",
            {"installed_version": "2024.1.0", "latest_version": "2024.2.0", "title": "HA Core"},
        ),
        _entity_state(
            "update.esphome",
            "off",
            {"installed_version": "2024.1.0", "latest_version": "2024.1.0", "title": "ESPHome"},
        ),
        _entity_state("sensor.temperature", "22.5", {}),  # should be excluded
    ]
    helper = UpdatesHelper(_make_hass_core(entities))
    result = helper.all()
    assert len(result) == 2
    entity_ids = [r.entity_id for r in result]
    assert "update.home_assistant_core" in entity_ids
    assert "update.esphome" in entity_ids


def test_all_empty_cache() -> None:
    """Empty entity cache returns empty list."""
    helper = UpdatesHelper(_make_hass_core([]))
    assert helper.all() == []


def test_all_no_update_entities() -> None:
    """Cache with no update.* entities returns empty list."""
    entities = [
        _entity_state("sensor.temperature", "22.5", {}),
        _entity_state("binary_sensor.motion", "on", {}),
    ]
    helper = UpdatesHelper(_make_hass_core(entities))
    assert helper.all() == []


# ---------------------------------------------------------------------------
# UpdatesHelper — HA disabled
# ---------------------------------------------------------------------------


def test_updates_helper_pending_raises_when_hass_disabled() -> None:
    """pending() raises DomovoyHassNotEnabledError when HA is not configured."""
    helper = UpdatesHelper(None)
    with pytest.raises(DomovoyHassNotEnabledError):
        helper.pending()


def test_updates_helper_all_raises_when_hass_disabled() -> None:
    """all() raises DomovoyHassNotEnabledError when HA is not configured."""
    helper = UpdatesHelper(None)
    with pytest.raises(DomovoyHassNotEnabledError):
        helper.all()


# ---------------------------------------------------------------------------
# UpdateInfo immutability and fields
# ---------------------------------------------------------------------------


def test_update_info_frozen() -> None:
    """UpdateInfo is a frozen dataclass."""
    info = UpdateInfo(
        entity_id="update.core",
        title="Core",
        installed_version="1.0",
        latest_version="1.1",
    )
    with pytest.raises((AttributeError, TypeError)):
        info.title = "Other"  # type: ignore[misc]


def test_update_info_fields() -> None:
    """UpdateInfo stores all four fields correctly."""
    info = UpdateInfo(
        entity_id="update.zigbee2mqtt",
        title="Zigbee2MQTT",
        installed_version="1.30.0",
        latest_version="1.31.0",
    )
    assert info.entity_id == "update.zigbee2mqtt"
    assert info.title == "Zigbee2MQTT"
    assert info.installed_version == "1.30.0"
    assert info.latest_version == "1.31.0"


def test_update_info_optional_versions() -> None:
    """UpdateInfo accepts None for version fields."""
    info = UpdateInfo(entity_id="update.x", title="X", installed_version=None, latest_version=None)
    assert info.installed_version is None
    assert info.latest_version is None


# ---------------------------------------------------------------------------
# SupervisorHelper — is_available()
# ---------------------------------------------------------------------------


def test_supervisor_is_available_true_when_supervisor_entity_present() -> None:
    """is_available() returns True when update.home_assistant_supervisor exists."""
    entities = [
        _entity_state("update.home_assistant_supervisor", "off", {}),
        _entity_state("update.home_assistant_core", "on", {}),
    ]
    helper = SupervisorHelper(_make_hass_core(entities))
    assert helper.is_available() is True


def test_supervisor_is_available_false_when_no_supervisor_entity() -> None:
    """is_available() returns False when no supervisor update entity is in cache."""
    entities = [
        _entity_state("update.home_assistant_core", "on", {}),
    ]
    helper = SupervisorHelper(_make_hass_core(entities))
    assert helper.is_available() is False


def test_supervisor_is_available_false_when_cache_empty() -> None:
    """is_available() returns False on empty cache."""
    helper = SupervisorHelper(_make_hass_core([]))
    assert helper.is_available() is False


def test_supervisor_is_available_raises_when_hass_disabled() -> None:
    """is_available() raises DomovoyHassNotEnabledError when HA is not configured."""
    helper = SupervisorHelper(None)
    with pytest.raises(DomovoyHassNotEnabledError):
        helper.is_available()


# ---------------------------------------------------------------------------
# SupervisorHelper — restart_addon()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_supervisor_restart_addon_calls_service() -> None:
    """restart_addon() calls hassio.addon_restart with the correct slug."""
    entities = [_entity_state("update.home_assistant_supervisor", "off", {})]
    core = _make_hass_core(entities)
    core.call_service = AsyncMock(return_value=None)

    helper = SupervisorHelper(core)
    await helper.restart_addon("core_zigbee2mqtt")

    core.call_service.assert_awaited_once_with(
        domain="hassio",
        service="addon_restart",
        service_data={"addon": "core_zigbee2mqtt"},
    )


@pytest.mark.asyncio
async def test_supervisor_restart_addon_raises_when_service_not_found() -> None:
    """restart_addon() maps 'service not found' error to HassSupervisorNotAvailableError."""
    entities = []  # no supervisor entity
    core = _make_hass_core(entities)
    core.call_service = AsyncMock(side_effect=_make_command_error("service not found in domain hassio"))

    helper = SupervisorHelper(core)
    with pytest.raises(HassSupervisorNotAvailableError) as exc_info:
        await helper.restart_addon("core_zigbee2mqtt")

    assert "core_zigbee2mqtt" in exc_info.value.operation


@pytest.mark.asyncio
async def test_supervisor_restart_addon_raises_when_unknown_action() -> None:
    """restart_addon() maps 'unknown' error to HassSupervisorNotAvailableError."""
    core = _make_hass_core([])
    core.call_service = AsyncMock(side_effect=_make_command_error("unknown action"))

    helper = SupervisorHelper(core)
    with pytest.raises(HassSupervisorNotAvailableError):
        await helper.restart_addon("my_addon")


@pytest.mark.asyncio
async def test_supervisor_restart_addon_reraises_other_errors() -> None:
    """restart_addon() re-raises errors not matching 'not found' / 'unknown'."""
    core = _make_hass_core([])
    core.call_service = AsyncMock(side_effect=_make_command_error("timeout connecting to supervisor"))

    helper = SupervisorHelper(core)
    with pytest.raises(HassApiCommandError):
        await helper.restart_addon("core_zigbee2mqtt")


@pytest.mark.asyncio
async def test_supervisor_restart_addon_raises_when_hass_disabled() -> None:
    """restart_addon() raises DomovoyHassNotEnabledError when HA is not configured."""
    helper = SupervisorHelper(None)
    with pytest.raises(DomovoyHassNotEnabledError):
        await helper.restart_addon("core_zigbee2mqtt")


@pytest.mark.asyncio
async def test_supervisor_restart_addon_warns_when_no_supervisor_entity() -> None:
    """restart_addon() proceeds (with warning) even if no supervisor update entity detected."""
    entities = []  # supervisor not in cache
    core = _make_hass_core(entities)
    core.call_service = AsyncMock(return_value=None)

    helper = SupervisorHelper(core)
    # Should not raise despite missing supervisor entity — best-effort check only
    with patch("domovoy.plugins.hass.updates._log") as mock_log:
        await helper.restart_addon("core_something")
        mock_log.warning.assert_called_once()

    core.call_service.assert_awaited_once()


# ---------------------------------------------------------------------------
# HassSupervisorNotAvailableError
# ---------------------------------------------------------------------------


def test_supervisor_not_available_error_default_message() -> None:
    """Default HassSupervisorNotAvailableError has a clear message."""
    exc = HassSupervisorNotAvailableError()
    assert "Supervisor" in str(exc)
    assert exc.operation == "supervisor operation"


def test_supervisor_not_available_error_custom_operation() -> None:
    """Custom operation string is embedded in the error."""
    exc = HassSupervisorNotAvailableError("restart_addon('core_zigbee2mqtt')")
    assert "core_zigbee2mqtt" in exc.operation


# ---------------------------------------------------------------------------
# Integration: UpdatesHelper and SupervisorHelper via HassPlugin attrs
# ---------------------------------------------------------------------------


def test_hass_plugin_exposes_updates_and_supervisor_attributes() -> None:
    """HassPlugin.updates and HassPlugin.supervisor are properly wired."""
    from unittest.mock import MagicMock

    from domovoy.plugins.hass import HassPlugin

    wrapper = MagicMock()
    wrapper.get_pluginx = MagicMock(return_value=MagicMock())

    entities = [
        _entity_state(
            "update.home_assistant_core",
            "on",
            {"installed_version": "2024.1.0", "latest_version": "2024.2.0", "title": "HA Core"},
        ),
        _entity_state("update.home_assistant_supervisor", "off", {}),
    ]
    core = _make_hass_core(entities)
    core.get_state = MagicMock(return_value=None)

    plugin = HassPlugin(name="hass", wrapper=wrapper, hass_core=core)

    # updates.pending() works
    pending = plugin.updates.pending()
    assert len(pending) == 1
    assert pending[0].entity_id == "update.home_assistant_core"

    # supervisor.is_available() works
    assert plugin.supervisor.is_available() is True


def test_hass_plugin_updates_and_supervisor_raise_when_disabled() -> None:
    """HassPlugin.updates/supervisor raise DomovoyHassNotEnabledError with no HA."""
    from unittest.mock import MagicMock

    from domovoy.plugins.hass import HassPlugin

    wrapper = MagicMock()
    plugin = HassPlugin(name="hass", wrapper=wrapper, hass_core=None)

    with pytest.raises(DomovoyHassNotEnabledError):
        plugin.updates.pending()

    with pytest.raises(DomovoyHassNotEnabledError):
        plugin.supervisor.is_available()
