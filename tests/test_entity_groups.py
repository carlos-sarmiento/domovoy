"""Tests for entity groups and aggregate-state listeners.

Covers:

- ``EntityGroup`` aggregate reads over a mocked state cache (``all``/``any``/
  ``count_where``/``entities_in``/``where``/``states``/``min``/``max``/``mean``),
  including empty groups, missing cache entries, non-numeric skips, and
  deduplication of member lists.
- ``HassPlugin.group()`` construction (incl. the HA-disabled error path and
  registry-sourced entity lists).
- ``CallbacksPlugin.listen_group()`` edge-triggered aggregate listeners: fires
  once on a False→True aggregate flip, does NOT fire on member changes that do
  not flip the aggregate, does not re-fire while the aggregate stays True,
  re-arms after the aggregate returns to False, and cleans up on app
  termination through the normal wrapper-owned callback path.
"""

from __future__ import annotations

import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.errors import DomovoyHassNotEnabledError
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.event_listener import EventListener
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.plugins.callbacks import CallbacksPlugin
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.entity_group import EntityGroup
from domovoy.plugins.hass.entity_id import EntityID

_UTC = "UTC"


# ---------------------------------------------------------------------------
# Test harness
# ---------------------------------------------------------------------------


class _FakeConfig:
    timezone = _UTC

    def get_timezone(self):
        import pytz  # noqa: PLC0415

        return pytz.timezone(self.timezone)

    def get_astral_location(self):
        return None


def _patch_config():
    cfg = _FakeConfig()
    return [
        patch("domovoy.plugins.callbacks.get_main_config", return_value=cfg),
        patch("domovoy.core.utils.get_main_config", return_value=cfg),
        patch("domovoy.core.services.callback_register.get_main_config", return_value=cfg),
        patch("domovoy.core.app_infra.get_main_config", return_value=cfg),
    ]


def _make_wrapper(*, status: AppStatus = AppStatus.RUNNING) -> AppWrapper:
    return AppWrapper(
        config=MagicMock(),
        app_name="test_app",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=status,
        logging_config_name="test",
        app_name_for_logs="TestApp.test_app",
    )


def _make_register() -> tuple[CallbackRegister, EventListener]:
    event_listener = EventListener(
        DomovoyServiceResources(
            start_dependent_apps_callback=AsyncMock(),
            stop_dependent_apps_callback=AsyncMock(),
            get_all_apps_by_name=AsyncMock(return_value={}),
        ),
    )
    resources = DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
    )
    with patch("domovoy.core.services.callback_register.get_main_config", return_value=_FakeConfig()):
        register = CallbackRegister(resources, event_listener)
    # No started scheduler needed: the harness invokes event callbacks directly.
    return register, event_listener


class _FakeStateCache:
    """Mocked HassCore state cache: only ``get_state`` is exercised by groups."""

    def __init__(self, states: dict[EntityID, str | None] | None = None) -> None:
        self._states: dict[EntityID, str] = {k: v for k, v in (states or {}).items() if v is not None}

    def set(self, entity_id: EntityID, state: str) -> None:
        self._states[entity_id] = state

    def remove(self, entity_id: EntityID) -> None:
        self._states.pop(entity_id, None)

    def get_state(self, entity_id: EntityID):
        if entity_id not in self._states:
            return None
        es = MagicMock()
        es.state = self._states[entity_id]
        return es


class _Harness:
    """A real CallbacksPlugin over a fake state cache.

    ``fire_state(entity, old, new)`` first updates the fake cache (mirroring
    HassCore, which updates its cache before dispatching the event) and then
    drives a ``state_changed`` delivery through the registration for that
    entity, exactly as the event listener would.
    """

    def __init__(self, cache: _FakeStateCache, *, status: AppStatus = AppStatus.RUNNING) -> None:
        self.cache = cache
        register, _event_listener = _make_register()
        self.wrapper = _make_wrapper(status=status)
        self.plugin = CallbacksPlugin("callbacks", self.wrapper, register)
        self.plugin._CallbacksPlugin__hass = None  # type: ignore[attr-defined]

    def group(self, entities: list[EntityID]) -> EntityGroup:
        return EntityGroup(entities, self.cache)  # type: ignore[arg-type]

    async def fire_state(self, entity: EntityID, old: str, new: str) -> None:
        # Mirror HassCore ordering: cache first, then the event fan-out.
        self.cache.set(entity, new)
        event_data: dict[str, Any] = {
            "entity_id": entity,
            "new_state": {"state": new},
            "old_state": {"state": old},
        }
        with patch("domovoy.plugins.callbacks.get_type_instance_for_entity_id", side_effect=lambda x: x):
            for reg in list(self.wrapper.event_callbacks.values()):
                await reg.callback(reg.id, "state_changed", event_data)


@pytest.fixture
def harness():
    patchers = _patch_config()
    for p in patchers:
        p.start()
    cache = _FakeStateCache()
    try:
        yield _Harness(cache)
    finally:
        for p in patchers:
            p.stop()


def _eids(*names: str) -> list[EntityID]:
    return [EntityID(n) for n in names]


# ---------------------------------------------------------------------------
# EntityGroup aggregate reads (mocked cache)
# ---------------------------------------------------------------------------


class TestEntityGroupReads:
    def _group(self, states: dict[str, str | None]) -> EntityGroup:
        cache = _FakeStateCache({EntityID(k): v for k, v in states.items()})
        return EntityGroup([EntityID(k) for k in states], cache)  # type: ignore[arg-type]

    def test_all_true_when_every_member_matches(self) -> None:
        g = self._group({"binary_sensor.a": "off", "binary_sensor.b": "off"})
        assert g.all("off")
        assert not g.all("on")

    def test_all_false_when_one_member_differs(self) -> None:
        g = self._group({"binary_sensor.a": "off", "binary_sensor.b": "on"})
        assert not g.all("off")

    def test_any_true_when_at_least_one_matches(self) -> None:
        g = self._group({"binary_sensor.a": "off", "binary_sensor.b": "on"})
        assert g.any("on")
        assert not g.any("idle")

    def test_empty_group_semantics(self) -> None:
        cache = _FakeStateCache()
        g = EntityGroup([], cache)  # type: ignore[arg-type]
        assert g.all("off")  # vacuous truth, matches Python's all([])
        assert not g.any("on")
        assert g.count_where("on") == 0
        assert g.entities_in("on") == []
        assert g.min() is None
        assert g.max() is None
        assert g.mean() is None
        assert g.states() == {}

    def test_count_where(self) -> None:
        g = self._group({"light.a": "on", "light.b": "on", "light.c": "off"})
        assert g.count_where("on") == 2
        assert g.count_where("off") == 1
        assert g.count_where("idle") == 0

    def test_entities_in_returns_matching_subset_in_order(self) -> None:
        g = self._group({"light.a": "on", "light.b": "off", "light.c": "on"})
        assert g.entities_in("on") == _eids("light.a", "light.c")

    def test_where_predicate(self) -> None:
        g = self._group({"sensor.a": "10", "sensor.b": "95", "sensor.c": "42"})
        low = g.where(lambda s: s is not None and float(s) < 50)  # type: ignore[arg-type]
        assert low == _eids("sensor.a", "sensor.c")

    def test_states_maps_members_to_raw_states(self) -> None:
        g = self._group({"sensor.a": "10", "sensor.b": "on"})
        assert g.states() == {EntityID("sensor.a"): "10", EntityID("sensor.b"): "on"}

    def test_missing_cache_entry_maps_to_none(self) -> None:
        cache = _FakeStateCache({EntityID("sensor.known"): "5"})
        g = EntityGroup(_eids("sensor.known", "sensor.ghost"), cache)  # type: ignore[arg-type]
        states = g.states()
        assert states[EntityID("sensor.known")] == "5"
        assert states[EntityID("sensor.ghost")] is None
        # A missing entry never equals a real state value.
        assert not g.all("5")
        assert g.any("5")

    def test_min_max_mean(self) -> None:
        g = self._group({"sensor.a": "10", "sensor.b": "20", "sensor.c": "30"})
        assert g.min() == 10.0
        assert g.max() == 30.0
        assert g.mean() == 20.0

    def test_numeric_aggregates_skip_unparseable_states(self) -> None:
        g = self._group({"sensor.a": "10", "sensor.b": "unavailable", "sensor.c": "20"})
        assert g.min() == 10.0
        assert g.max() == 20.0
        assert g.mean() == 15.0

    def test_numeric_aggregates_all_unparseable_returns_none(self) -> None:
        g = self._group({"sensor.a": "unknown", "sensor.b": "unavailable"})
        assert g.min() is None
        assert g.max() is None
        assert g.mean() is None

    def test_reads_are_live_not_snapshots(self) -> None:
        cache = _FakeStateCache({EntityID("light.a"): "off"})
        g = EntityGroup(_eids("light.a"), cache)  # type: ignore[arg-type]
        assert g.all("off")
        cache.set(EntityID("light.a"), "on")
        assert not g.all("off")
        assert g.any("on")

    def test_duplicates_removed_first_occurrence_wins(self) -> None:
        cache = _FakeStateCache({EntityID("light.a"): "on", EntityID("light.b"): "off"})
        g = EntityGroup(_eids("light.a", "light.b", "light.a"), cache)  # type: ignore[arg-type]
        assert g.entities == _eids("light.a", "light.b")
        assert g.count_where("on") == 1

    def test_entities_property_returns_copy(self) -> None:
        cache = _FakeStateCache()
        g = EntityGroup(_eids("light.a"), cache)  # type: ignore[arg-type]
        ents = g.entities
        ents.append(EntityID("light.b"))
        assert g.entities == _eids("light.a")

    def test_repr_names_members(self) -> None:
        cache = _FakeStateCache()
        g = EntityGroup(_eids("light.a", "light.b"), cache)  # type: ignore[arg-type]
        assert repr(g) == "EntityGroup([light.a, light.b])"


# ---------------------------------------------------------------------------
# HassPlugin.group() construction
# ---------------------------------------------------------------------------


class TestHassPluginGroup:
    def _make_plugin(self, hass_core) -> HassPlugin:  # noqa: ANN001
        patchers = _patch_config()
        for p in patchers:
            p.start()
        try:
            wrapper = _make_wrapper()
            with patch.object(HassPlugin, "__init__", lambda self, *a, **k: None):  # noqa: ARG005
                plugin = HassPlugin.__new__(HassPlugin)
            plugin._HassPlugin__hass = hass_core  # type: ignore[attr-defined]
            plugin._wrapper = wrapper
            return plugin
        finally:
            for p in patchers:
                p.stop()

    def test_group_returns_entity_group_over_hass_core(self) -> None:
        cache = _FakeStateCache({EntityID("light.a"): "on"})
        plugin = self._make_plugin(cache)
        g = plugin.group(_eids("light.a"))
        assert isinstance(g, EntityGroup)
        assert g.any("on")

    def test_group_raises_when_hass_disabled(self) -> None:
        plugin = self._make_plugin(None)
        with pytest.raises(DomovoyHassNotEnabledError):
            plugin.group(_eids("light.a"))

    def test_group_from_registry_sourced_list(self) -> None:
        """Groups compose with registry helpers return list[EntityID]
        which feeds straight into group() (e.g. entities_in_area -> group)."""
        cache = _FakeStateCache(
            {
                EntityID("light.kitchen_main"): "on",
                EntityID("light.kitchen_strip"): "off",
            },
        )
        plugin = self._make_plugin(cache)
        # What registry.entities(area="kitchen", domain="light") would return.
        registry_result = _eids("light.kitchen_main", "light.kitchen_strip")
        g = plugin.group(registry_result)
        assert g.entities == registry_result
        assert g.any("on")
        assert not g.all("on")
        assert g.entities_in("off") == _eids("light.kitchen_strip")


# ---------------------------------------------------------------------------
# listen_group: edge-triggered aggregate listeners
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestListenGroup:
    async def test_fires_once_when_aggregate_flips_true(self, harness: _Harness) -> None:
        """'Fire when the last door closes' — one fire for the flipping change only."""
        a, b = _eids("binary_sensor.front", "binary_sensor.back")
        harness.cache.set(a, "on")
        harness.cache.set(b, "on")
        g = harness.group([a, b])
        fired: list[int] = []

        harness.plugin.listen_group(g, lambda: fired.append(1), when=lambda g: g.all("off"))

        await harness.fire_state(a, "on", "off")  # aggregate still False
        assert fired == []

        await harness.fire_state(b, "on", "off")  # last door closes -> flips True
        assert fired == [1]

    async def test_member_change_without_aggregate_change_does_not_fire(self, harness: _Harness) -> None:
        a, b, c = _eids("light.a", "light.b", "light.c")
        for e in (a, b, c):
            harness.cache.set(e, "off")
        g = harness.group([a, b, c])
        fired: list[int] = []

        # any("on") flips when the FIRST light turns on.
        harness.plugin.listen_group(g, lambda: fired.append(1), when=lambda g: g.any("on"))

        await harness.fire_state(a, "off", "on")  # flips False -> True
        assert fired == [1]

        # Aggregate already True: more lights turning on must NOT re-fire.
        await harness.fire_state(b, "off", "on")
        await harness.fire_state(c, "off", "on")
        assert fired == [1]

    async def test_rearms_after_aggregate_returns_false(self, harness: _Harness) -> None:
        a, b = _eids("binary_sensor.d1", "binary_sensor.d2")
        harness.cache.set(a, "off")
        harness.cache.set(b, "off")
        g = harness.group([a, b])
        fired: list[int] = []

        harness.plugin.listen_group(g, lambda: fired.append(1), when=lambda g: g.any("on"))

        await harness.fire_state(a, "off", "on")  # False -> True: fire #1
        assert fired == [1]

        await harness.fire_state(a, "on", "off")  # True -> False: no fire, re-arm
        assert fired == [1]

        await harness.fire_state(b, "off", "on")  # False -> True again: fire #2
        assert fired == [1, 1]

    async def test_count_where_threshold_predicate(self, harness: _Harness) -> None:
        a, b, c = _eids("binary_sensor.w1", "binary_sensor.w2", "binary_sensor.w3")
        for e in (a, b, c):
            harness.cache.set(e, "off")
        g = harness.group([a, b, c])
        fired: list[int] = []

        harness.plugin.listen_group(g, lambda: fired.append(1), when=lambda g: g.count_where("on") >= 2)

        await harness.fire_state(a, "off", "on")  # count=1: no fire
        assert fired == []
        await harness.fire_state(b, "off", "on")  # count=2: fire
        assert fired == [1]
        await harness.fire_state(c, "off", "on")  # count=3: still True, no re-fire
        assert fired == [1]

    async def test_async_callback_is_awaited(self, harness: _Harness) -> None:
        a = EntityID("binary_sensor.solo")
        harness.cache.set(a, "off")
        g = harness.group([a])
        fired: list[str] = []

        async def cb() -> None:
            fired.append("async")

        harness.plugin.listen_group(g, cb, when=lambda g: g.any("on"))
        await harness.fire_state(a, "off", "on")
        assert fired == ["async"]

    async def test_initially_true_aggregate_does_not_fire_until_reentry(self, harness: _Harness) -> None:
        """A predicate already True at registration must not fire on unrelated
        member changes; it fires only after leaving and re-entering the condition."""
        a, b = _eids("light.x", "light.y")
        harness.cache.set(a, "on")
        harness.cache.set(b, "off")
        g = harness.group([a, b])
        fired: list[int] = []

        harness.plugin.listen_group(g, lambda: fired.append(1), when=lambda g: g.any("on"))

        # Aggregate is True from the start; another member turning on is not an edge.
        await harness.fire_state(b, "off", "on")
        assert fired == []

        # Leave the condition entirely...
        await harness.fire_state(a, "on", "off")
        await harness.fire_state(b, "on", "off")
        assert fired == []

        # ...and re-enter: NOW it fires.
        await harness.fire_state(a, "off", "on")
        assert fired == [1]

    async def test_returns_one_callback_id_per_member(self, harness: _Harness) -> None:
        a, b, c = _eids("light.p", "light.q", "light.r")
        for e in (a, b, c):
            harness.cache.set(e, "off")
        g = harness.group([a, b, c])

        ids = harness.plugin.listen_group(g, lambda: None, when=lambda g: g.any("on"))
        assert len(ids) == 3
        for cid in ids:
            assert cid in harness.wrapper.event_callbacks

    async def test_cancel_all_ids_unregisters_group_listener(self, harness: _Harness) -> None:
        a, b = _eids("light.m", "light.n")
        harness.cache.set(a, "off")
        harness.cache.set(b, "off")
        g = harness.group([a, b])
        fired: list[int] = []

        ids = harness.plugin.listen_group(g, lambda: fired.append(1), when=lambda g: g.any("on"))
        for cid in ids:
            harness.plugin.cancel_callback(cid)

        assert harness.wrapper.event_callbacks == {}

    async def test_listeners_are_wrapper_owned_for_termination_cleanup(self, harness: _Harness) -> None:
        """The registrations live in wrapper.event_callbacks — the same store the
        engine drains on app termination/hot-reload — so cleanup is automatic."""
        a = EntityID("light.owned")
        harness.cache.set(a, "off")
        g = harness.group([a])

        ids = harness.plugin.listen_group(g, lambda: None, when=lambda g: g.any("on"))
        assert set(ids) == set(harness.wrapper.event_callbacks.keys())

    async def test_terminated_app_does_not_invoke_callback(self, harness: _Harness) -> None:
        a = EntityID("light.t")
        harness.cache.set(a, "off")
        g = harness.group([a])
        fired: list[int] = []

        harness.plugin.listen_group(g, lambda: fired.append(1), when=lambda g: g.any("on"))

        # Simulate the app being terminated (status guard in instrumentation).
        harness.wrapper.status = AppStatus.TERMINATED
        await harness.fire_state(a, "off", "on")
        assert fired == []

    async def test_multiple_group_listeners_are_independent(self, harness: _Harness) -> None:
        a, b = _eids("binary_sensor.g1", "binary_sensor.g2")
        harness.cache.set(a, "off")
        harness.cache.set(b, "off")
        g = harness.group([a, b])
        any_fired: list[int] = []
        all_fired: list[int] = []

        harness.plugin.listen_group(g, lambda: any_fired.append(1), when=lambda g: g.any("on"))
        harness.plugin.listen_group(g, lambda: all_fired.append(1), when=lambda g: g.all("on"))

        await harness.fire_state(a, "off", "on")
        assert any_fired == [1]
        assert all_fired == []

        await harness.fire_state(b, "off", "on")
        assert any_fired == [1]
        assert all_fired == [1]

    async def test_numeric_aggregate_predicate(self, harness: _Harness) -> None:
        """min() over battery sensors: page once when the lowest battery dips below 20."""
        a, b = _eids("sensor.batt1", "sensor.batt2")
        harness.cache.set(a, "80")
        harness.cache.set(b, "55")
        g = harness.group([a, b])
        fired: list[int] = []

        def low_battery(grp: EntityGroup) -> bool:
            lowest = grp.min()
            return lowest is not None and lowest < 20

        harness.plugin.listen_group(g, lambda: fired.append(1), when=low_battery)

        await harness.fire_state(b, "55", "45")  # min=45: no fire
        assert fired == []
        await harness.fire_state(b, "45", "15")  # min=15: fire
        assert fired == [1]
        await harness.fire_state(a, "80", "18")  # min still <20: no re-fire
        assert fired == [1]
