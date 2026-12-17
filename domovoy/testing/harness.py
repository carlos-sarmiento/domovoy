from __future__ import annotations

import asyncio
import datetime
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Self, cast
from zoneinfo import ZoneInfo

import domovoy.plugins.callbacks as callbacks_module
from domovoy.applications import AppBase, AppConfigBase, EmptyAppConfig
from domovoy.applications.decorators import _register_declarative_callbacks
from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppStatus, AppWrapper, SchedulerCallbackRegistration
from domovoy.core.collect import collect_registrations
from domovoy.core.configuration import _override_main_config, get_main_config, load_main_config_from_yaml
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.event_listener import EventListener
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.core.services.storage.core import StorageCore
from domovoy.plugins.apps import AppsPlugin
from domovoy.plugins.callbacks import CallbacksPlugin
from domovoy.plugins.conditions import ConditionsPlugin
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.types import EntityID, HassData, PrimitiveHassValue
from domovoy.plugins.http import HttpPlugin
from domovoy.plugins.llm import LlmPlugin
from domovoy.plugins.logger import LoggerPlugin
from domovoy.plugins.meta import MetaPlugin
from domovoy.plugins.mqtt import MqttPlugin
from domovoy.plugins.notify import NotifyPlugin
from domovoy.plugins.servents import ServentsPlugin
from domovoy.plugins.storage import StoragePlugin
from domovoy.plugins.tasks import TasksPlugin
from domovoy.plugins.time import TimePlugin
from domovoy.plugins.utils import UtilsPlugin

from .clock import FakeClock, HarnessJob, coerce_timedelta, describe_task, is_same_registration, registration_first_fire
from .hass_fake import FakeHassCore
from .service_calls import ServiceCalls
from .stubs import RecordingHttpCore, RecordingNotifyCore


@dataclass
class _SleepJob:
    fires_at: datetime.datetime
    future: asyncio.Future[None]
    order: int


type _InitialState = tuple[EntityID | str, PrimitiveHassValue, HassData | None]


class TestHarness[TApp: AppBase[Any]]:
    """Public harness for running Domovoy apps in tests."""

    __test__ = False

    def __init__(
        self,
        app_class: type[TApp],
        config: AppConfigBase | None = None,
        *,
        app_name: str | None = None,
        timezone: str = "UTC",
        latitude: float = 41.8781,
        longitude: float = -87.6298,
        start_time: datetime.datetime | None = None,
        initial_states: list[_InitialState] | None = None,
    ) -> None:
        self.app_class = app_class
        self.config = config if config is not None else EmptyAppConfig()
        self.app_name = app_name or app_class.__name__
        self.timezone = timezone
        self.latitude = latitude
        self.longitude = longitude
        self.clock = FakeClock(start_time, timezone=timezone)
        self.initial_states = list(initial_states or [])
        self.service_calls = ServiceCalls()
        self.http = RecordingHttpCore()
        self.notify = RecordingNotifyCore()
        self.wrapper: AppWrapper | None = None
        self.app: TApp | None = None
        self.hass_core: FakeHassCore | None = None
        self.event_listener: EventListener | None = None
        self.callback_register: CallbackRegister | None = None
        self.storage_core: StorageCore | None = None
        self._jobs: dict[str, HarnessJob] = {}
        self._sleepers: list[_SleepJob] = []
        self._in_flight_scheduler: set[str] = set()
        self._job_order = 0
        self._sleep_order = 0
        self._preexisting_tasks: set[asyncio.Task[Any]] = set()
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self._old_main_config: Any = None
        self._had_main_config = False
        self._patches: list[tuple[object, str, object]] = []
        self._started = False
        self._stopped = False

    @classmethod
    def from_module(
        cls,
        path: str | Path,
        *,
        index: int = 0,
        app_suffix: str = "_apps",
        timezone: str = "UTC",
        latitude: float = 41.8781,
        longitude: float = -87.6298,
        start_time: datetime.datetime | None = None,
        initial_states: list[_InitialState] | None = None,
    ) -> TestHarness[AppBase[Any]]:
        result = collect_registrations([str(path)], app_suffix=app_suffix)
        if result.import_errors:
            file, exc = next(iter(result.import_errors.items()))
            msg = f"Could not import {file}: {exc}"
            raise RuntimeError(msg) from exc
        active = [app for app in result.apps if not app.ignored]
        if index >= len(active):
            msg = f"No collected app at index {index}; collected {len(active)} app(s)"
            raise IndexError(msg)
        collected = active[index]
        return TestHarness(
            cast("type[AppBase[Any]]", collected.app_class),
            cast("AppConfigBase | None", collected.config),
            app_name=collected.app_name,
            timezone=timezone,
            latitude=latitude,
            longitude=longitude,
            start_time=start_time,
            initial_states=initial_states,
        )

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.stop()

    async def start(self) -> Self:
        if self._started:
            return self
        self._started = True
        self._stopped = False
        self._tmpdir = tempfile.TemporaryDirectory(prefix="domovoy-testing-")
        tmp_path = Path(self._tmpdir.name)
        self._install_main_config(tmp_path)
        self._patch_clock_functions()
        self._preexisting_tasks = set(asyncio.all_tasks())

        resources = DomovoyServiceResources(
            start_dependent_apps_callback=self._noop_async,
            stop_dependent_apps_callback=self._noop_async,
            get_all_apps_by_name=self._get_all_apps_by_name,
            app_path=str(tmp_path),
            config={},
        )
        self.event_listener = EventListener(resources)
        self.event_listener.start()
        self.callback_register = CallbackRegister(resources, self.event_listener)
        self.hass_core = FakeHassCore(self.event_listener, self.clock, self.service_calls)
        for entity_id, value, attributes in self.initial_states:
            self.hass_core.set_state(entity_id, value, attributes)
        self.storage_core = StorageCore(tmp_path / "storage.db")

        wrapper = self._build_wrapper()
        self.wrapper = wrapper
        self._build_plugins(wrapper)

        wrapper.status = AppStatus.INITIALIZING
        await wrapper.get_pluginx(ServentsPlugin).create_declared_entities(wrapper.app)
        await wrapper.app.initialize()
        wrapper.status = AppStatus.RUNNING
        self.callback_register.register_all_callbacks(wrapper)
        _register_declarative_callbacks(wrapper.app)
        self._sync_jobs()
        if wrapper.status != AppStatus.RUNNING:
            msg = f"Harness app {self.app_name!r} did not reach RUNNING status"
            raise RuntimeError(msg)
        await self.settle()
        return self

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        wrapper = self.wrapper
        if wrapper is not None:
            wrapper.status = AppStatus.FINALIZING
            self._jobs.clear()
            self._in_flight_scheduler.clear()
            for sleeper in self._sleepers:
                if not sleeper.future.done():
                    sleeper.future.cancel()
            self._sleepers.clear()
            if wrapper.tasks_plugin is not None:
                cancel_all = getattr(wrapper.tasks_plugin, "cancel_all", None)
                if cancel_all is not None:
                    result = cancel_all()
                    if asyncio.iscoroutine(result):
                        await result
            try:
                await wrapper.app.finalize()
            finally:
                if self.callback_register is not None:
                    self.callback_register.cancel_all_callbacks(wrapper)
                wrapper.status = AppStatus.TERMINATED

        if self.event_listener is not None:
            self.event_listener.stop()
        if self.storage_core is not None:
            await self.storage_core.stop()
        self._restore_clock_functions()
        self._restore_main_config()
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None

    async def inject_state(
        self,
        entity_id: EntityID | str,
        value: PrimitiveHassValue,
        attributes: HassData | None = None,
    ) -> None:
        self._require_started()
        await self._get_hass_core().inject_state(entity_id, value, attributes)
        await self.settle()

    async def press_button(self, name: str) -> None:
        self._require_started()
        event_listener = self._get_event_listener()
        payload: dict[str, Any] = {"name": name, "event_name": name}
        # Prefer the button's actually-registered event (a ServEnt button
        # listens on ``servent.<app_name>.<event_name_to_fire>``); fall back to
        # the common event shapes only when no matching listener is found.
        events = self._registered_button_events(name) or self._button_event_candidates(name)
        for event_name in events:
            await event_listener.publish_event(event_name, payload)
        await self.settle()

    def _registered_button_events(self, name: str) -> list[str]:
        wrapper = self.wrapper
        if wrapper is None:
            return []
        return [
            event_name
            for registration in wrapper.event_callbacks.values()
            for event_name in registration.events
            if event_name == name or event_name.endswith(f".{name}")
        ]

    def _button_event_candidates(self, name: str) -> list[str]:
        slug = name.replace(" ", "_").lower()
        return [
            name,
            f"button.{name}",
            f"button.{slug}",
            f"servent.{name}",
            f"servent.{self.app_name}.{name}",
        ]

    async def fire_event(self, event_type: str, data: dict[str, Any] | None = None) -> None:
        self._require_started()
        await self._get_hass_core().fire_event(event_type, data)
        await self.settle()

    async def advance_time(self, interval: datetime.timedelta | float) -> None:
        self._require_was_started()
        delta = coerce_timedelta(interval)
        target = self.clock.now + delta
        while True:
            self._sync_jobs()
            due = [job for job in self._jobs.values() if job.fires_at <= target]
            due_sleepers = [sleeper for sleeper in self._sleepers if sleeper.fires_at <= target]
            if not due and not due_sleepers:
                break
            next_job = min(due, key=lambda item: (item.fires_at, item.order)) if due else None
            next_sleep = min(due_sleepers, key=lambda item: (item.fires_at, item.order)) if due_sleepers else None
            if next_sleep is not None and (
                next_job is None or (next_sleep.fires_at, next_sleep.order) < (next_job.fires_at, next_job.order)
            ):
                self.clock.now = next_sleep.fires_at
                self._wake_sleep(next_sleep)
            elif next_job is not None:
                self.clock.now = next_job.fires_at
                await self._fire_job(next_job)
            await self.settle()
        self.clock.now = target
        await self.settle()

    async def settle(self, *, max_iterations: int = 1000) -> None:
        current = asyncio.current_task()
        for _ in range(max_iterations):
            await asyncio.sleep(0)
            pending = [
                task
                for task in asyncio.all_tasks()
                if task is not current
                and task not in self._preexisting_tasks
                and not task.done()
                and not self._is_waiting_on_harness_sleep(task)
            ]
            if not pending:
                return
        pending = [
            task
            for task in asyncio.all_tasks()
            if task is not current
            and task not in self._preexisting_tasks
            and not task.done()
            and not self._is_waiting_on_harness_sleep(task)
        ]
        rendered = "\n".join(describe_task(task) for task in pending)
        msg = f"settle() exceeded {max_iterations} iterations with pending harness tasks:\n{rendered}"
        raise RuntimeError(msg)

    @asynccontextmanager
    async def running(self) -> AsyncIterator[TestHarness[TApp]]:
        await self.start()
        try:
            yield self
        finally:
            await self.stop()

    def _install_main_config(self, tmp_path: Path) -> None:
        try:
            self._old_main_config = get_main_config()
            self._had_main_config = True
        except Exception:
            self._old_main_config = None
            self._had_main_config = False

        config_yaml = f"""
app_suffix: _apps
app_path: {tmp_path.as_posix()}
timezone: {self.timezone}
install_pip_dependencies: false
storage:
  database_path: {(tmp_path / "storage.db").as_posix()}
astral:
  name: Test Location
  region: Test
  timezone: {self.timezone}
  latitude: {self.latitude}
  longitude: {self.longitude}
"""
        _override_main_config(cast("Any", None))
        load_main_config_from_yaml(config_yaml, "<domovoy.testing>")

    def _restore_main_config(self) -> None:
        if self._had_main_config:
            _override_main_config(self._old_main_config)
        else:
            _override_main_config(cast("Any", None))

    def _patch_clock_functions(self) -> None:
        def fake_now() -> datetime.datetime:
            return self.clock.now

        self._set_patch(callbacks_module, "_now_in_config_tz", fake_now)
        self._set_patch(callbacks_module, "get_datetime_now_with_config_timezone", fake_now)

    def _restore_clock_functions(self) -> None:
        while self._patches:
            obj, attr, value = self._patches.pop()
            setattr(obj, attr, value)

    def _set_patch(self, obj: object, attr: str, value: object) -> None:
        self._patches.append((obj, attr, getattr(obj, attr)))
        setattr(obj, attr, value)

    def _build_wrapper(self) -> AppWrapper:
        return AppWrapper(
            config=self.config,
            app_name=self.app_name,
            class_name=self.app_class.__name__,
            module_name=self.app_class.__module__,
            filepath="<domovoy.testing>",
            status=AppStatus.CREATED,
            logging_config_name=None,  # type: ignore[arg-type]
            app_name_for_logs=self.app_name,
        )

    def _build_plugins(self, wrapper: AppWrapper) -> None:
        callback_register = self._get_callback_register()
        hass_core = self._get_hass_core()
        storage_core = self._get_storage_core()

        log = LoggerPlugin("log", wrapper)
        meta = MetaPlugin("meta", wrapper, self._restart_noop)
        hass = HassPlugin("hass", wrapper, hass_core)  # type: ignore[arg-type]
        callbacks = CallbacksPlugin("callbacks", wrapper, callback_register)
        callbacks._now = lambda: self.clock.now  # type: ignore[method-assign]  # noqa: SLF001
        conditions = ConditionsPlugin("conditions", wrapper)
        apps = AppsPlugin("apps", wrapper, callback_register)
        servents = ServentsPlugin("servents", wrapper)
        http = HttpPlugin("http", wrapper, self.http)  # type: ignore[arg-type]
        notify = NotifyPlugin("notify", wrapper, self.notify)  # type: ignore[arg-type]
        llm = LlmPlugin("llm", wrapper, None)
        mqtt = MqttPlugin("mqtt", wrapper, None, callback_register)
        storage = StoragePlugin("storage", wrapper, storage_core)
        utils = UtilsPlugin("utils", wrapper)
        time = TimePlugin("time", wrapper)
        time.sleep_for = self._sleep_for  # type: ignore[method-assign]
        time.now = self._time_now  # type: ignore[method-assign]
        time.today = self._time_today  # type: ignore[method-assign]
        time.timedelta_from_now = self._time_delta_from_now  # type: ignore[method-assign]
        tasks = TasksPlugin("tasks", wrapper)

        for plugin in (
            log,
            meta,
            hass,
            callbacks,
            conditions,
            apps,
            servents,
            http,
            notify,
            llm,
            mqtt,
            storage,
            utils,
            time,
            tasks,
        ):
            wrapper.register_plugin(plugin, plugin.name)

        wrapper.tasks_plugin = tasks
        wrapper.prepare_all_plugins()
        wrapper.app = self.app_class(
            self.config,
            meta,
            log,
            callbacks,
            hass,
            conditions,
            apps,
            servents,
            http,
            notify,
            llm,
            mqtt,
            storage,
            utils,
            time,
            tasks,
        )
        self.app = cast("TApp", wrapper.app)

    async def _fire_job(self, job: HarnessJob) -> None:
        wrapper = self.wrapper
        if wrapper is None:
            return
        registration = wrapper.scheduler_callbacks.get(job.callback_id)
        if registration is None:
            self._jobs.pop(job.callback_id, None)
            return

        self._jobs.pop(job.callback_id, None)
        self._in_flight_scheduler.add(job.callback_id)
        task = asyncio.create_task(registration.callback(job.callback_id), name=f"domovoy-testing:{job.callback_id}")
        task.add_done_callback(
            lambda _task, callback_id=job.callback_id: self._in_flight_scheduler.discard(callback_id),
        )

        current = wrapper.scheduler_callbacks.get(job.callback_id)
        if current is None:
            await self.settle()
            return
        if not is_same_registration(current, job.registration):
            self._add_job_for_registration(job.callback_id, current)
            await self.settle()
            return
        next_fire = job.next_fire_after(job.fires_at, job.fires_at)
        if next_fire is not None:
            self._job_order += 1
            self._jobs[job.callback_id] = HarnessJob(
                callback_id=job.callback_id,
                fires_at=next_fire,
                registration=current,
                order=self._job_order,
                previous_fire_time=job.fires_at,
            )
        await self.settle()

    def _sync_jobs(self) -> None:
        wrapper = self.wrapper
        if wrapper is None:
            return
        for callback_id in list(self._jobs):
            if callback_id not in wrapper.scheduler_callbacks:
                self._jobs.pop(callback_id, None)
        for callback_id, registration in wrapper.scheduler_callbacks.items():
            if callback_id not in self._jobs and callback_id not in self._in_flight_scheduler:
                self._add_job_for_registration(callback_id, registration)

    def _add_job_for_registration(self, callback_id: str, registration: SchedulerCallbackRegistration) -> None:
        if not registration.is_registered:
            return
        fires_at = registration_first_fire(registration, now=self.clock.now)
        if fires_at is None:
            return
        if fires_at.tzinfo is None:
            fires_at = fires_at.replace(tzinfo=ZoneInfo(self.timezone))
        self._job_order += 1
        self._jobs[callback_id] = HarnessJob(
            callback_id=callback_id,
            fires_at=fires_at,
            registration=registration,
            order=self._job_order,
        )

    async def _noop_async(self) -> None:
        return None

    async def _restart_noop(self) -> None:
        return None

    async def _sleep_for(self, interval: Interval) -> None:
        delta = interval.to_timedelta()
        if delta <= datetime.timedelta(0):
            return
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._sleep_order += 1
        self._sleepers.append(
            _SleepJob(
                fires_at=self.clock.now + delta,
                future=future,
                order=self._sleep_order,
            ),
        )
        await future

    def _wake_sleep(self, sleeper: _SleepJob) -> None:
        self._sleepers = [item for item in self._sleepers if item is not sleeper]
        if not sleeper.future.done():
            sleeper.future.set_result(None)

    def _is_waiting_on_harness_sleep(self, task: asyncio.Task[Any]) -> bool:
        waiter = getattr(task, "_fut_waiter", None)
        return self._future_waits_on_harness_sleep(waiter, set())

    def _future_waits_on_harness_sleep(self, waiter: object, seen: set[int]) -> bool:
        if waiter is None:
            return False
        waiter_id = id(waiter)
        if waiter_id in seen:
            return False
        seen.add(waiter_id)
        if any(waiter is sleeper.future for sleeper in self._sleepers):
            return True
        child_waiters = getattr(waiter, "_children", None)
        if child_waiters is None:
            return False
        return all(
            child.done() or self._future_waits_on_harness_sleep(getattr(child, "_fut_waiter", None), seen)
            for child in child_waiters
        )

    def _time_now(self, *, tz: datetime.tzinfo | None = None) -> datetime.datetime:
        if tz is None:
            return self.clock.now
        return self.clock.now.astimezone(tz)

    def _time_today(self, *, tz: datetime.tzinfo | None = None) -> datetime.date:
        return self._time_now(tz=tz).date()

    def _time_delta_from_now(
        self,
        date: datetime.datetime | str,
        target_tz: datetime.tzinfo | None = None,
    ) -> datetime.timedelta:
        if isinstance(date, str):
            from dateutil.parser import parse  # noqa: PLC0415

            date = parse(date)
        if date.tzinfo is None:
            date = date.replace(tzinfo=ZoneInfo(self.timezone))
        now = self._time_now(tz=target_tz)
        return now - date.astimezone(now.tzinfo)

    async def _get_all_apps_by_name(self) -> dict[str, AppWrapper]:
        if self.wrapper is None:
            return {}
        return {self.app_name: self.wrapper}

    def _require_started(self) -> None:
        if not self._started or self._stopped:
            msg = "TestHarness is not running; use await harness.start() or async with TestHarness(...)"
            raise RuntimeError(msg)

    def _require_was_started(self) -> None:
        if not self._started:
            msg = "TestHarness has not been started; use await harness.start() or async with TestHarness(...)"
            raise RuntimeError(msg)

    def _get_hass_core(self) -> FakeHassCore:
        if self.hass_core is None:
            msg = "FakeHassCore is not initialized"
            raise RuntimeError(msg)
        return self.hass_core

    def _get_event_listener(self) -> EventListener:
        if self.event_listener is None:
            msg = "EventListener is not initialized"
            raise RuntimeError(msg)
        return self.event_listener

    def _get_callback_register(self) -> CallbackRegister:
        if self.callback_register is None:
            msg = "CallbackRegister is not initialized"
            raise RuntimeError(msg)
        return self.callback_register

    def _get_storage_core(self) -> StorageCore:
        if self.storage_core is None:
            msg = "StorageCore is not initialized"
            raise RuntimeError(msg)
        return self.storage_core
