"""Regression tests for the HassCore connection lifecycle (core.py)."""

from __future__ import annotations

import asyncio
import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from domovoy.plugins.hass.api import HassApiConnectionState
from domovoy.plugins.hass.core import EntityState, HassCore
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
from domovoy.plugins.hass.exceptions import HassApiCommandError, HassApiConnectionError
from domovoy.plugins.hass.types import EntityID


def make_entity_state(entity_id_str: str, last_updated: datetime.datetime) -> EntityState:
    return EntityState.from_dict(
        {
            "entity_id": entity_id_str,
            "state": "on",
            "last_changed": last_updated,
            "last_updated": last_updated,
            "attributes": {},
            "context": {},
        },
    )


def make_state_snapshot(entity_id_str: str, last_updated: datetime.datetime) -> dict[str, Any]:
    return {
        "entity_id": entity_id_str,
        "state": "on",
        "last_changed": last_updated,
        "last_updated": last_updated,
        "attributes": {},
        "context": {},
    }


def make_core() -> tuple[HassCore, AsyncMock, MagicMock]:
    """Build a HassCore with a mock api and mock resources.

    Returns (core, mock_api, resources).
    """
    resources = MagicMock()
    resources.config = {"hass_url": "ws://localhost:8123", "hass_access_token": "token"}
    resources.start_dependent_apps_callback = AsyncMock()
    resources.stop_dependent_apps_callback = AsyncMock()

    event_publisher = MagicMock()
    event_publisher.publish_event = AsyncMock()

    core = HassCore(resources, event_publisher)

    mock_api = AsyncMock()
    mock_api.stop = MagicMock()  # stop() is sync
    mock_api.is_connected = MagicMock(return_value=True)  # sync
    # Inject the api directly so we bypass __connect_to_hass / real websocket.
    core._HassCore__hass_api = mock_api  # type: ignore[attr-defined]
    core._HassCore__is_running = True  # type: ignore[attr-defined]

    return core, mock_api, resources


def get_cache(core: HassCore) -> dict[EntityID, EntityState]:
    return core._HassCore__entity_state_cache  # type: ignore[attr-defined]


def set_reload_reason(core: HassCore, reason: str | None) -> None:
    core._HassCore__reload_reason = reason  # type: ignore[attr-defined]


def get_reload_reason(core: HassCore) -> str | None:
    return core._HassCore__reload_reason  # type: ignore[attr-defined]


# --- snapshot merge respects last_updated and evicts ghosts ---


@pytest.mark.asyncio
async def test_setup_does_not_regress_newer_state() -> None:
    core, mock_api, _ = make_core()

    newer = datetime.datetime(2026, 1, 1, 12, 0, 0, tzinfo=datetime.UTC)
    older = datetime.datetime(2026, 1, 1, 11, 0, 0, tzinfo=datetime.UTC)

    entity_id = "light.living_room"

    # Cache already holds a newer live state.
    tid = get_type_instance_for_entity_id(entity_id)
    get_cache(core)[tid] = make_entity_state(entity_id, newer)

    # Snapshot arrives with an older state for the same entity.
    mock_api.get_states.return_value = [make_state_snapshot(entity_id, older)]

    await core.setup()

    # The newer live state must survive.
    assert get_cache(core)[tid].last_updated == newer


@pytest.mark.asyncio
async def test_setup_evicts_ghost_entities() -> None:
    core, mock_api, _ = make_core()

    ts = datetime.datetime(2026, 1, 1, 12, 0, 0, tzinfo=datetime.UTC)

    ghost_id = get_type_instance_for_entity_id("light.deleted")
    kept_id = get_type_instance_for_entity_id("light.kept")

    get_cache(core)[ghost_id] = make_entity_state("light.deleted", ts)
    get_cache(core)[kept_id] = make_entity_state("light.kept", ts)

    # Snapshot only includes the kept entity.
    mock_api.get_states.return_value = [make_state_snapshot("light.kept", ts)]

    await core.setup()

    assert kept_id in get_cache(core)
    assert ghost_id not in get_cache(core)


# --- removing an entity absent from the cache does not raise ---


@pytest.mark.asyncio
async def test_state_changed_removal_of_uncached_entity_publishes_event() -> None:
    core, _, _ = make_core()
    event_publisher = core._HassCore__event_publisher  # type: ignore[attr-defined]

    # new_state=None for an entity never seen before.
    event_data = {"entity_id": "light.never_seen", "new_state": None, "old_state": {}}

    # Should not raise, and should publish the per-entity removal event.
    await core._HassCore__all_events_callback("state_changed", event_data)  # type: ignore[attr-defined]

    published = {call.args[0] for call in event_publisher.publish_event.call_args_list}
    assert "state_changed=light.never_seen" in published


# --- __is_hass_up degrades gracefully without ServEnts ---


@pytest.mark.asyncio
@pytest.mark.parametrize(("state", "expected"), [("RUNNING", True), ("STARTING", False), (None, False)])
async def test_is_hass_up_checks_core_state_when_command_unknown(state, expected) -> None:
    core, mock_api, _ = make_core()

    err = HassApiCommandError(
        command_id=1,
        code="unknown_command",  # type: ignore[arg-type]
        message="unknown command",
        full_response={},
        original_command={},
    )
    mock_api.send_command.side_effect = err
    mock_api.get_config.return_value = {"state": state}

    result = await core._HassCore__is_hass_up()  # type: ignore[attr-defined]
    assert result is expected


@pytest.mark.asyncio
async def test_is_hass_up_returns_false_on_connection_error() -> None:
    core, mock_api, _ = make_core()
    mock_api.send_command.side_effect = HassApiConnectionError()

    # Must not propagate — the notification task would die otherwise.
    result = await core._HassCore__is_hass_up()  # type: ignore[attr-defined]
    assert result is False


@pytest.mark.asyncio
async def test_is_hass_up_false_on_other_command_error() -> None:
    core, mock_api, _ = make_core()
    err = HassApiCommandError(
        command_id=1,
        code=42,
        message="something else",
        full_response={},
        original_command={},
    )
    mock_api.send_command.side_effect = err

    result = await core._HassCore__is_hass_up()  # type: ignore[attr-defined]
    assert result is False


# --- is_connected() reflects the live socket, not __is_running ---


@pytest.mark.asyncio
async def test_is_connected_tracks_live_connection_state() -> None:
    core, mock_api, _ = make_core()
    set_reload_reason(core, "hass_restart")
    mock_api.subscribe_events.return_value = 1
    mock_api.get_states.return_value = []
    mock_api.send_command.return_value = {"is_hass_up": True}

    # Engine is "running" (make_core sets __is_running=True) but the socket has
    # not connected yet — is_connected() must be False, not True.
    assert core.is_connected() is False

    gen = core._HassCore__connection_generation  # type: ignore[attr-defined]
    await core._HassCore__connection_state_updated(  # type: ignore[attr-defined]
        HassApiConnectionState.CONNECTED,
        gen,
    )
    assert core.is_connected() is True

    # A clean stop clears the connection flag.
    await core.stop()
    assert core.is_connected() is False


# --- a healthy reconnect after hass_restart restarts apps ---


@pytest.mark.asyncio
async def test_connected_recovers_from_missed_hass_started() -> None:
    core, mock_api, resources = make_core()

    # Simulate: homeassistant_stop stopped the apps, and the corresponding
    # homeassistant_started event was never delivered.
    set_reload_reason(core, "hass_restart")

    mock_api.subscribe_events.return_value = 1
    mock_api.get_states.return_value = []
    # ServEnts probe reports up immediately.
    mock_api.send_command.return_value = {"is_hass_up": True}

    gen = core._HassCore__connection_generation  # type: ignore[attr-defined]
    await core._HassCore__connection_state_updated(  # type: ignore[attr-defined]
        HassApiConnectionState.CONNECTED,
        gen,
    )

    # Apps must have been restarted and the reload reason cleared.
    resources.start_dependent_apps_callback.assert_awaited()
    assert get_reload_reason(core) is None


# --- a socket that dies mid-wait aborts the HA-up wait ---


@pytest.mark.asyncio
async def test_wait_for_hass_up_aborts_when_connection_drops() -> None:
    core, mock_api, resources = make_core()
    set_reload_reason(core, "disconnected")
    mock_api.subscribe_events.return_value = 1
    mock_api.get_states.return_value = []
    # HA is still starting, and then the socket dies: every probe fails fast.
    mock_api.send_command.side_effect = HassApiConnectionError()
    mock_api.is_connected.side_effect = [True, False]

    gen = core._HassCore__connection_generation  # type: ignore[attr-defined]
    async with asyncio.timeout(5):  # previously burned the full 5-minute wait
        await core._HassCore__connection_state_updated(  # type: ignore[attr-defined]
            HassApiConnectionState.CONNECTED,
            gen,
        )

    # Apps start on the next connection, not on this dead one.
    resources.start_dependent_apps_callback.assert_not_awaited()
    assert get_reload_reason(core) == "disconnected"


# --- stale-generation notifications are ignored ---


@pytest.mark.asyncio
async def test_stale_generation_notification_is_ignored() -> None:
    core, mock_api, _ = make_core()
    set_reload_reason(core, "init")
    mock_api.subscribe_events.return_value = 1
    mock_api.get_states.return_value = []

    current_gen = core._HassCore__connection_generation  # type: ignore[attr-defined]

    # A notification from a superseded api instance (older generation).
    await core._HassCore__connection_state_updated(  # type: ignore[attr-defined]
        HassApiConnectionState.CONNECTED,
        current_gen - 1,
    )

    # Nothing should have happened — no subscription, no setup.
    mock_api.subscribe_events.assert_not_called()


# --- connection handlers are serialized by the lock ---


@pytest.mark.asyncio
async def test_connection_handlers_are_serialized() -> None:
    core, mock_api, _ = make_core()
    set_reload_reason(core, "disconnected")

    order: list[str] = []

    mock_api.subscribe_events.return_value = 1
    mock_api.get_states.return_value = []

    hass_up_gate = asyncio.Event()

    async def slow_is_hass_up(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        order.append("connected-start")
        await hass_up_gate.wait()
        order.append("connected-end")
        return {"is_hass_up": True}

    mock_api.send_command.side_effect = slow_is_hass_up

    gen = core._HassCore__connection_generation  # type: ignore[attr-defined]

    connected_task = asyncio.create_task(
        core._HassCore__connection_state_updated(  # type: ignore[attr-defined]
            HassApiConnectionState.CONNECTED,
            gen,
        ),
    )

    # Let the CONNECTED handler enter and block on the hass-up probe.
    await asyncio.sleep(0.01)
    assert order == ["connected-start"]

    async def marker_disconnect() -> None:
        # This handler must not run until the CONNECTED handler releases the lock.
        order.append("disconnected")

    # Fire a DISCONNECTED for the same generation. It should queue on the lock.
    disconnect_task = asyncio.create_task(
        core._HassCore__connection_state_updated(  # type: ignore[attr-defined]
            HassApiConnectionState.DISCONNECTED,
            gen,
        ),
    )
    await asyncio.sleep(0.01)

    # DISCONNECTED handler is still blocked behind the lock.
    assert "connected-end" not in order

    # Release the CONNECTED handler.
    hass_up_gate.set()
    await connected_task
    await disconnect_task

    # CONNECTED fully completed before DISCONNECTED handling touched anything.
    assert order.index("connected-end") < len(order)
    assert order[:2] == ["connected-start", "connected-end"]


# --- homeassistant_stop teardown is detached (not bounded by 5s) ---


@pytest.mark.asyncio
async def test_homeassistant_stop_detaches_app_teardown() -> None:
    core, _, resources = make_core()
    set_reload_reason(core, None)

    teardown_started = asyncio.Event()
    teardown_release = asyncio.Event()

    async def slow_stop() -> None:
        teardown_started.set()
        await teardown_release.wait()

    resources.stop_dependent_apps_callback.side_effect = slow_stop

    # The event callback should return promptly even though teardown is slow.
    await asyncio.wait_for(
        core._HassCore__all_events_callback("homeassistant_stop", {}),  # type: ignore[attr-defined]
        timeout=1.0,
    )

    # Teardown runs as a detached task, not inline.
    await asyncio.wait_for(teardown_started.wait(), timeout=1.0)
    assert get_reload_reason(core) == "hass_restart"

    teardown_release.set()
    # Allow the detached task to finish.
    await asyncio.sleep(0.01)


# --- service definitions are cached at the HassCore level ---


@pytest.mark.asyncio
async def test_service_definitions_are_cached() -> None:
    core, mock_api, _ = make_core()
    mock_api.get_services.return_value = {"light": {}}

    first = await core.get_service_definitions()
    second = await core.get_service_definitions()

    assert first == {"light": {}}
    assert second == {"light": {}}
    # Only fetched once — the second call hit the cache.
    mock_api.get_services.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_service_definition_requests_share_one_fetch() -> None:
    core, mock_api, _ = make_core()
    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()

    async def slow_fetch() -> dict[str, Any]:
        fetch_started.set()
        await release_fetch.wait()
        return {"light": {}}

    mock_api.get_services.side_effect = slow_fetch

    requests = [asyncio.create_task(core.get_service_definitions()) for _ in range(100)]
    await fetch_started.wait()
    await asyncio.sleep(0)
    release_fetch.set()

    results = await asyncio.gather(*requests)

    assert results == [{"light": {}}] * 100
    mock_api.get_services.assert_awaited_once()


@pytest.mark.asyncio
async def test_service_definitions_reset_refetches() -> None:
    core, mock_api, _ = make_core()
    mock_api.get_services.return_value = {"light": {}}

    await core.get_service_definitions()
    await core.get_service_definitions(reset=True)

    assert mock_api.get_services.await_count == 2


@pytest.mark.asyncio
async def test_reconnect_invalidates_service_definition_cache() -> None:
    core, mock_api, _ = make_core()
    mock_api.get_services.return_value = {"light": {}}
    mock_api.subscribe_events.return_value = 1
    mock_api.get_states.return_value = []

    # Prime the cache.
    await core.get_service_definitions()
    mock_api.get_services.assert_awaited_once()

    # A fresh CONNECTED handler must clear the cache.
    set_reload_reason(core, "init")
    gen = core._HassCore__connection_generation  # type: ignore[attr-defined]
    await core._HassCore__connection_state_updated(  # type: ignore[attr-defined]
        HassApiConnectionState.CONNECTED,
        gen,
    )

    await core.get_service_definitions()
    assert mock_api.get_services.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["init", "disconnected", "hass_restart"])
async def test_connected_waits_for_ha_startup_without_servents(reason, monkeypatch):
    core, api, resources = make_core()
    set_reload_reason(core, reason)
    api.subscribe_events.return_value = 1
    api.get_states.return_value = []
    api.send_command.side_effect = HassApiCommandError(
        command_id=1,
        code="unknown_command",  # type: ignore[arg-type]
        message="unknown command",
        full_response={},
        original_command={},
    )
    ready = asyncio.Event()
    probing = asyncio.Event()

    async def get_config():
        probing.set()
        return {"state": "RUNNING" if ready.is_set() else "STARTING"}

    api.get_config.side_effect = get_config
    monkeypatch.setattr("domovoy.plugins.hass.core._HASS_UP_WAIT_INTERVAL", 0.001)
    task = asyncio.create_task(core._HassCore__handle_connected())  # type: ignore[attr-defined]
    try:
        await asyncio.wait_for(probing.wait(), timeout=1)
        api.get_states.assert_not_awaited()
        resources.start_dependent_apps_callback.assert_not_awaited()
        ready.set()
        await asyncio.wait_for(task, timeout=1)
        api.get_states.assert_awaited_once()
        assert get_reload_reason(core) is None
        if reason != "init":
            resources.start_dependent_apps_callback.assert_awaited_once()
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_started_event_does_not_duplicate_connected_start():
    core, api, resources = make_core()
    set_reload_reason(core, "hass_restart")
    api.get_states.return_value = []
    async with core._HassCore__connection_lock:  # type: ignore[attr-defined]
        await core._HassCore__all_events_callback("homeassistant_started", {})  # type: ignore[attr-defined]
        await asyncio.sleep(0)
        resources.start_dependent_apps_callback.assert_not_awaited()
        await core.start_apps()
        set_reload_reason(core, None)
    await asyncio.sleep(0)
    resources.start_dependent_apps_callback.assert_awaited_once()


@pytest.mark.asyncio
async def test_core_readiness_fallback_survives_disconnect():
    core, api, _ = make_core()
    api.send_command.side_effect = HassApiCommandError(
        command_id=1,
        code="unknown_command",  # type: ignore[arg-type]
        message="unknown command",
        full_response={},
        original_command={},
    )
    api.get_config.side_effect = HassApiConnectionError()
    assert await core._HassCore__is_hass_up() is False  # type: ignore[attr-defined]
