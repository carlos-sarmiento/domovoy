from __future__ import annotations

import asyncio
import datetime

import pytest

from domovoy.applications import AppBase, EmptyAppConfig
from domovoy.applications.decorators import on_state
from domovoy.applications.types import Interval
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
from domovoy.plugins.servents.descriptors import ServEntSensorDef
from domovoy.testing import TestHarness

motion = get_type_instance_for_entity_id("binary_sensor.motion")
light = get_type_instance_for_entity_id("light.kitchen")


class ListenerApp(AppBase[EmptyAppConfig]):
    def __init__(self, *args):
        super().__init__(*args)
        self.events: list[tuple[object, object, object]] = []

    async def initialize(self) -> None:
        self.callbacks.listen_state(motion, self.on_motion)

    async def on_motion(self, entity_id=None, old=None, new=None) -> None:
        self.events.append((entity_id, old, new))


async def test_listener_fires_on_injected_state_and_records_times_called() -> None:
    async with TestHarness(ListenerApp) as harness:
        await harness.inject_state(motion, "off")
        await harness.inject_state(motion, "on")

        assert harness.app is not None
        assert harness.app.events == [(motion, None, "off"), (motion, "off", "on")]
        assert harness.wrapper is not None
        registrations = list(harness.wrapper.event_callbacks.values())
        assert len(registrations) == 1
        assert registrations[0].times_called == 2


class FilterApp(AppBase[EmptyAppConfig]):
    def __init__(self, *args):
        super().__init__(*args)
        self.values: list[object] = []

    async def initialize(self) -> None:
        self.callbacks.listen_state(motion, self.on_motion, to="on")

    async def on_motion(self, new=None) -> None:
        self.values.append(new)


async def test_to_filter_passes_and_blocks() -> None:
    async with TestHarness(FilterApp) as harness:
        await harness.inject_state(motion, "off")
        await harness.inject_state(motion, "on")
        await harness.inject_state(motion, "off")

        assert harness.app is not None
        assert harness.app.values == ["on"]


class ForHoldApp(AppBase[EmptyAppConfig]):
    def __init__(self, *args):
        super().__init__(*args)
        self.values: list[object] = []

    async def initialize(self) -> None:
        self.callbacks.listen_state(motion, self.on_motion, to="on", for_=Interval(seconds=5))

    async def on_motion(self, new=None) -> None:
        self.values.append(new)


async def test_for_hold_releases_exactly_at_boundary() -> None:
    async with TestHarness(ForHoldApp) as harness:
        await harness.inject_state(motion, "off")
        await harness.inject_state(motion, "on")
        await harness.advance_time(datetime.timedelta(seconds=4, milliseconds=999))

        assert harness.app is not None
        assert harness.app.values == []

        await harness.advance_time(datetime.timedelta(milliseconds=1))

        assert harness.app.values == ["on"]


class DebounceApp(AppBase[EmptyAppConfig]):
    def __init__(self, *args):
        super().__init__(*args)
        self.values: list[object] = []

    async def initialize(self) -> None:
        self.callbacks.listen_state(motion, self.on_motion, debounce=Interval(seconds=5))

    async def on_motion(self, new=None) -> None:
        self.values.append(new)


async def test_debounce_trailing_edge_coalesces_rapid_injects() -> None:
    async with TestHarness(DebounceApp) as harness:
        await harness.inject_state(motion, "off")
        await harness.advance_time(1)
        await harness.inject_state(motion, "on")
        await harness.advance_time(1)
        await harness.inject_state(motion, "off")
        await harness.advance_time(4)

        assert harness.app is not None
        assert harness.app.values == []

        await harness.advance_time(1)

        assert harness.app.values == ["off"]


class RunEveryApp(AppBase[EmptyAppConfig]):
    def __init__(self, *args):
        super().__init__(*args)
        self.ticks = 0

    async def initialize(self) -> None:
        self.callbacks.run_every(
            Interval(seconds=10),
            self.tick,
            start=self.callbacks._now() + datetime.timedelta(seconds=10),
        )

    async def tick(self) -> None:
        self.ticks += 1


async def test_run_every_fires_repeatedly_across_time_window() -> None:
    async with TestHarness(RunEveryApp) as harness:
        await harness.advance_time(35)

        assert harness.app is not None
        assert harness.app.ticks == 3


class RestartTimerApp(AppBase[EmptyAppConfig]):
    def __init__(self, *args):
        super().__init__(*args)
        self.fired = 0
        self.handle = None

    async def initialize(self) -> None:
        self.handle = self.callbacks.timer(Interval(seconds=10), self.fire)

    async def fire(self) -> None:
        self.fired += 1


async def test_timer_handle_restart_pushes_fire_out() -> None:
    async with TestHarness(RestartTimerApp) as harness:
        assert harness.app is not None
        assert harness.app.handle is not None
        await harness.advance_time(5)
        harness.app.handle.restart()
        await harness.advance_time(9)

        assert harness.app.fired == 0

        await harness.advance_time(1)

        assert harness.app.fired == 1


class CascadeApp(AppBase[EmptyAppConfig]):
    def __init__(self, *args):
        super().__init__(*args)
        self.events: list[str] = []

    async def initialize(self) -> None:
        self.callbacks.run_in(Interval(seconds=5), self.first)

    async def first(self) -> None:
        self.events.append("first")
        self.callbacks.run_in(Interval(seconds=5), self.second)

    async def second(self) -> None:
        self.events.append("second")


async def test_advance_time_fires_cascaded_jobs_inside_window() -> None:
    async with TestHarness(CascadeApp) as harness:
        await harness.advance_time(10)

        assert harness.app is not None
        assert harness.app.events == ["first", "second"]


class ServiceApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        await self.hass.call_service("light.turn_on", entity_id=light, brightness=128)


async def test_service_calls_subset_last_and_never_called_assertions() -> None:
    async with TestHarness(ServiceApp) as harness:
        harness.service_calls.assert_called_with("light.turn_on", brightness=128)
        assert harness.service_calls.last is not None
        assert harness.service_calls.last.name == "light.turn_on"
        harness.service_calls.assert_never_called("light.turn_off")

        with pytest.raises(AssertionError):
            harness.service_calls.assert_never_called("light.turn_on")


class ServentApp(AppBase[EmptyAppConfig]):
    def __init__(self, *args):
        super().__init__(*args)
        self.changed: list[tuple[object, object]] = []
        self.switch = None

    async def initialize(self) -> None:
        self.switch = await self.servents.create_switch(
            "enabled",
            "Enabled",
            default_state=False,
            on_change=self.on_changed,
        )
        await self.switch.set_to(True)

    async def on_changed(self, new, old) -> None:
        self.changed.append((new, old))


async def test_servent_create_set_to_visible_in_cache_and_on_change_fires() -> None:
    async with TestHarness(ServentApp) as harness:
        assert harness.hass_core is not None
        assert harness.app is not None
        assert harness.app.switch is not None
        matches = harness.hass_core.get_entity_id_by_attribute(
            "servent_id", harness.app.switch.entity_config.servent_id
        )
        assert matches
        state = harness.hass_core.get_state(matches[0])
        assert state is not None
        assert state.state == "on"

        await harness.inject_state(matches[0], "off", {"servent_id": harness.app.switch.entity_config.servent_id})

        assert harness.app.changed[-1] == (False, True)


async def test_servent_registry_entry_uses_sensor_prefixed_unique_id() -> None:
    """The fake mirrors the component: registry unique_id is 'sensor-<servent_id>'.

    This lets orphan detection and per-entity removal exercise the same
    prefix-stripping path as production against the fake.
    """
    async with TestHarness(ServentApp) as harness:
        assert harness.hass_core is not None
        assert harness.app is not None
        assert harness.app.switch is not None
        servent_id = harness.app.switch.entity_config.servent_id

        registry = harness.hass_core.get_registry_entities()
        entry = next(e for e in registry.values() if e.platform == "servents")
        assert entry.unique_id == f"sensor-{servent_id}"

        # A live entity (state cache holds its servent_id) is NOT an orphan.
        orphans = harness.app.servents.list_orphaned_servent_entities()
        assert orphans == []

        # Removing it drops both the state and the registry entry.
        await harness.app.servents.remove_entity(servent_id, force=True)
        assert harness.hass_core.get_registry_entities() == {}
        assert harness.hass_core.get_entity_id_by_attribute("servent_id", servent_id) == []


class DeclarativeApp(AppBase[EmptyAppConfig]):
    status = ServEntSensorDef("status", "Status", default_state="booting")

    def __init__(self, *args):
        super().__init__(*args)
        self.seen_in_initialize = False

    async def initialize(self) -> None:
        self.seen_in_initialize = self.status is not None
        await self.status.set_to("ready")


async def test_declarative_descriptor_created_before_initialize() -> None:
    async with TestHarness(DeclarativeApp) as harness:
        assert harness.app is not None
        assert harness.app.seen_in_initialize is True
        assert harness.hass_core is not None
        matches = harness.hass_core.get_entity_id_by_attribute(
            "servent_id", harness.app.status.entity_config.servent_id
        )
        state = harness.hass_core.get_state(matches[0])
        assert state is not None
        assert state.state == "ready"


class DecoratorApp(AppBase[EmptyAppConfig]):
    def __init__(self, *args):
        super().__init__(*args)
        self.values: list[object] = []

    @on_state(motion, to="on")
    async def decorated_motion(self, new=None) -> None:
        self.values.append(new)


async def test_decorators_register_and_fire() -> None:
    async with TestHarness(DecoratorApp) as harness:
        await harness.inject_state(motion, "off")
        await harness.inject_state(motion, "on")

        assert harness.app is not None
        assert harness.app.values == ["on"]


class SettleAndStopApp(AppBase[EmptyAppConfig]):
    def __init__(self, *args):
        super().__init__(*args)
        self.values: list[str] = []

    async def initialize(self) -> None:
        self.callbacks.listen_state(motion, self.on_motion)
        self.callbacks.run_in(Interval(seconds=10), self.timer)

    async def on_motion(self, new=None) -> None:
        await asyncio.sleep(0)
        self.values.append(f"state:{new}")

    async def timer(self) -> None:
        self.values.append("timer")


async def test_settle_drains_async_callbacks_and_stop_cancels_pending_timers() -> None:
    harness = TestHarness(SettleAndStopApp)
    await harness.start()
    assert harness.app is not None

    await harness.inject_state(motion, "on")

    assert harness.app.values == ["state:on"]

    await harness.stop()
    await harness.advance_time(20)

    assert harness.app.values == ["state:on"]
