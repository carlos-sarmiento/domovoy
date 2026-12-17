import datetime
import enum
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any

import strawberry
from apscheduler.job import Job

from domovoy.core.app_infra import (
    AppWrapper,
    CallbackRegistration,
    EventCallbackRegistration,
    MqttCallbackRegistration,
    SchedulerCallbackRegistration,
    WebhookCallbackRegistration,
)
from domovoy.core.callback_history import CallbackInvocation
from domovoy.core.configuration import get_main_config
from domovoy.core.logging.ring_buffer_handler import LogEntry
from domovoy.core.reload_history import AppReloadOutcome, ReloadEvent
from domovoy.core.services.history import merge_logs_with_history
from domovoy.core.utils import get_callback_name
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
from domovoy.plugins.servents import ServentsPlugin

if TYPE_CHECKING:
    from domovoy.plugins.hass.core import HassCore


@strawberry.enum
class LogLevel(enum.Enum):
    TRACE = 5
    DEBUG = logging.DEBUG
    INFO = logging.INFO
    WARNING = logging.WARNING
    ERROR = logging.ERROR
    CRITICAL = logging.CRITICAL


@strawberry.type
class LogEntryType:
    timestamp: datetime.datetime
    level: str
    logger_name: str
    app_name: str | None
    message: str

    def __init__(self, entry: LogEntry) -> None:
        self.timestamp = entry.timestamp
        self.level = entry.level
        self.logger_name = entry.logger_name
        self.app_name = entry.app_name
        self.message = entry.message


@strawberry.type
class LogConnection:
    def __init__(self, entries: list[LogEntryType]) -> None:
        self.__entries = entries

    @strawberry.field
    def nodes(self) -> list[LogEntryType]:
        return self.__entries

    @strawberry.field
    def count(self) -> int:
        return len(self.__entries)


@strawberry.type
class ShutdownResult:
    success: bool
    message: str


@strawberry.type
class AppReloadOutcomeType:
    """Per-app outcome of one reload cascade."""

    app_name: str
    status: str
    status_before: str | None = None
    first_error_line: str | None = None
    regressed: bool = False

    def __init__(self, outcome: AppReloadOutcome) -> None:
        self.app_name = outcome.app_name
        self.status = str(outcome.status)
        self.status_before = outcome.status_before
        self.first_error_line = outcome.first_error_line
        self.regressed = outcome.regressed


@strawberry.type
class ReloadEventType:
    """A single recorded hot-reload cascade."""

    reload_id: int
    timestamp: datetime.datetime
    trigger: str
    trigger_files: list[str]
    modules_reloaded: list[str]
    apps_terminated: list[str]
    apps_started: list[str]
    outcome: str
    old_code_still_running: bool
    first_error_line: str | None
    duration_ms: float
    summary: str
    app_outcomes: list[AppReloadOutcomeType]

    def __init__(self, event: ReloadEvent) -> None:
        self.reload_id = event.reload_id
        self.timestamp = event.timestamp
        self.trigger = str(event.trigger)
        self.trigger_files = list(event.trigger_files)
        self.modules_reloaded = list(event.modules_reloaded)
        self.apps_terminated = list(event.apps_terminated)
        self.apps_started = list(event.apps_started)
        self.outcome = str(event.outcome)
        self.old_code_still_running = event.old_code_still_running
        self.first_error_line = event.first_error_line
        self.duration_ms = event.duration_ms
        self.summary = event.summary_line()
        self.app_outcomes = [AppReloadOutcomeType(o) for o in event.app_outcomes]


@strawberry.type
class ReloadResult:
    """Result of a reload-on-demand mutation."""

    success: bool
    message: str
    event: ReloadEventType | None = None


@strawberry.type
class RestartResult:
    """Result of a restartApp mutation.

    Restart re-runs the app's ``initialize()`` (terminate + reinitialize) — the
    same engine path MCP ``restart_app`` uses. It does NOT re-import the module
    (that is what ``reloadApp`` does). ``status`` is the app's lifecycle status
    after the restart attempt (RUNNING on success, FAILED if initialize threw).
    """

    success: bool
    message: str
    app_name: str
    status: str | None = None


@strawberry.type
class CallbackInvocationType:
    """A single recorded callback invocation."""

    timestamp: datetime.datetime
    callback_id: str
    outcome: str
    duration_ms: float | None = None
    trigger_summary: str | None = None
    payload: str | None = None
    exception_repr: str | None = None
    traceback_tail: str | None = None
    skip_reason: str | None = None

    def __init__(self, record: CallbackInvocation) -> None:
        self.timestamp = record.timestamp
        self.callback_id = record.callback_id
        self.outcome = str(record.outcome)
        self.duration_ms = record.duration_ms
        self.trigger_summary = record.trigger_summary
        self.payload = record.payload
        self.exception_repr = record.exception_repr
        self.traceback_tail = record.traceback_tail
        self.skip_reason = record.skip_reason


@strawberry.type
class ServentEntityType:
    """A single servent entity created by an app."""

    servent_id: str
    entity_type: str
    name: str
    device_id: str
    entity_id: str | None = None
    is_registered: bool
    is_disabled: bool
    registration_status: str

    def __init__(self, data: dict[str, Any]) -> None:
        self.servent_id = data["servent_id"]
        self.entity_type = data["entity_type"]
        self.name = data["name"]
        self.device_id = data["device_id"]
        self.entity_id = data.get("entity_id")
        self.is_registered = bool(data.get("is_registered", self.entity_id is not None))
        self.is_disabled = bool(data.get("is_disabled", False))
        self.registration_status = str(
            data.get("registration_status", "registered" if self.is_registered else "missing"),
        )


@strawberry.type
class ServentEntityConnection:
    def __init__(self, entities: Sequence[ServentEntityType]) -> None:
        self.__entities = entities

    @strawberry.field
    def nodes(self) -> Sequence[ServentEntityType]:
        return self.__entities

    @strawberry.field
    def count(self) -> int:
        return len(self.__entities)


@strawberry.interface
class AppCallback:
    def __init__(
        self,
        registration: SchedulerCallbackRegistration
        | EventCallbackRegistration
        | WebhookCallbackRegistration
        | MqttCallbackRegistration,
    ) -> None:
        self._registration: CallbackRegistration = registration
        self.id = registration.id
        self.callback = get_callback_name(registration.callback)
        self.is_registered = registration.is_registered
        self.callback_type = "unknown"
        self.times_called = registration.times_called
        self.last_call_datetime = registration.last_call_datetime
        self.last_error_datetime = registration.last_error_datetime
        # Listener filters + pending stable-state timers, e.g.
        # "to='on', for_=300s (1 pending)". None when the callback has no filters.
        self.description = registration.description

    id: str
    callback: str
    is_registered: bool
    callback_type: str
    times_called: int
    last_call_datetime: datetime.datetime | None = None
    last_error_datetime: datetime.datetime | None = None
    description: str | None = None

    @strawberry.field
    def invocations(self, limit: int = 20) -> list[CallbackInvocationType]:
        """Newest-first invocation history for this callback."""
        history = self._registration.history
        if history is None:
            return []
        return [CallbackInvocationType(r) for r in history.recent(limit)]


@strawberry.type
class AppCallbackConnection:
    def __init__(self, app_callbacks: Sequence[AppCallback]) -> None:
        self.__app_callbacks = app_callbacks

    @strawberry.field
    def nodes(self) -> Sequence[AppCallback]:
        return self.__app_callbacks

    @strawberry.field
    def count(self) -> int:
        return len(self.__app_callbacks)


@strawberry.type
class SchedulerJob:
    next_run_at: datetime.datetime
    is_pending_on_scheduler: bool

    def __init__(self, job: Job) -> None:
        self.next_run_at = job.next_run_time
        self.is_pending_on_scheduler = job.pending


@strawberry.type
class SchedulerCallback(AppCallback):
    trigger: str | None = None
    start: datetime.datetime | None = None
    job: SchedulerJob | None = None

    def __init__(self, registration: SchedulerCallbackRegistration) -> None:
        super().__init__(registration)

        self.callback_type = "scheduler"
        self.trigger = str(registration.trigger)
        self.start = registration.start

        if registration.job is not None:
            self.job = SchedulerJob(registration.job)


@strawberry.type
class EventCallback(AppCallback):
    events: list[str] | None = None

    def __init__(self, registration: EventCallbackRegistration) -> None:
        super().__init__(registration)

        self.callback_type = "event"
        self.events = registration.events


@strawberry.type
class WebhookCallback(AppCallback):
    webhook_path: str | None = None

    def __init__(self, registration: WebhookCallbackRegistration) -> None:
        super().__init__(registration)

        self.callback_type = "webhook"
        self.webhook_path = registration.webhook_path


@strawberry.type
class MqttCallback(AppCallback):
    """One MQTT subscription registered via ``self.mqtt.listen()``."""

    topic_filter: str | None = None
    qos: int = 0

    def __init__(self, registration: MqttCallbackRegistration) -> None:
        super().__init__(registration)

        self.callback_type = "mqtt"
        self.topic_filter = registration.topic_filter
        self.qos = registration.qos


@strawberry.type
class Entity:
    """Entity state from the HassCore cache."""

    entity_id: str
    state: str
    attributes: str
    last_changed: datetime.datetime
    last_updated: datetime.datetime


@strawberry.type
class EntityConnection:
    def __init__(self, entities: Sequence[Entity]) -> None:
        self.__entities = entities

    @strawberry.field
    def nodes(self) -> Sequence[Entity]:
        return self.__entities

    @strawberry.field
    def count(self) -> int:
        return len(self.__entities)


def build_schema(
    *,
    get_all_apps_by_name: Callable[[], Awaitable[dict[str, AppWrapper]]],
    get_log_entries: Callable[..., list[LogEntry]],
    request_shutdown: Callable[[], None] | None,
    enable_shutdown_mutation: bool = False,
    get_reload_history: Callable[[int | None], list[ReloadEvent]] | None = None,
    reload_on_demand: Callable[[str], Awaitable[Any]] | None = None,
    enable_reload_mutation: bool = False,
    restart_app: Callable[[str], Awaitable[Any]] | None = None,
    hass_core: HassCore | None = None,
    # Returns the ring buffer's oldest retained timestamp so the
    # logs resolver can fall through to persistent history when `since` predates
    # the buffer. None disables fall-through (persistence off / older callers).
    log_floor_source: Callable[[], datetime.datetime | None] | None = None,
) -> strawberry.Schema:
    @strawberry.type
    class Application:
        app_name: str
        class_name: str
        filepath: str
        module_name: str
        status: str

        def __init__(self, app_wrapper: AppWrapper) -> None:
            self.__app_wrapper = app_wrapper
            self.app_name = app_wrapper.app_name
            self.class_name = app_wrapper.class_name
            self.filepath = app_wrapper.filepath
            self.module_name = app_wrapper.module_name
            self.status = app_wrapper.status

        @strawberry.field
        async def callbacks(self) -> AppCallbackConnection:
            scheduler_callbacks = [SchedulerCallback(x) for x in self.__app_wrapper.scheduler_callbacks.values()]
            event_callbacks = [EventCallback(x) for x in self.__app_wrapper.event_callbacks.values()]
            webhook_callbacks = [WebhookCallback(x) for x in self.__app_wrapper.webhook_callbacks.values()]
            mqtt_callbacks = [MqttCallback(x) for x in self.__app_wrapper.mqtt_callbacks.values()]

            return AppCallbackConnection(scheduler_callbacks + event_callbacks + webhook_callbacks + mqtt_callbacks)

        @strawberry.field
        def logs(self, level: LogLevel | None = None, limit: int = 100) -> LogConnection:
            min_level = level.value if level is not None else None
            entries = get_log_entries(app_name=self.app_name, min_level=min_level, limit=limit)
            return LogConnection([LogEntryType(e) for e in entries])

        @strawberry.field
        def servent_entities(self) -> ServentEntityConnection:
            entities_data = []
            try:
                servents_plugin = self.__app_wrapper.get_plugin(ServentsPlugin)
                if servents_plugin is not None:
                    entities_data = servents_plugin.list_entities()
            except Exception:  # noqa: S110
                # Gracefully handle missing servents plugin or other errors
                pass
            return ServentEntityConnection([ServentEntityType(e) for e in entities_data])

    @strawberry.type
    class RootQuery:
        @strawberry.field
        async def applications(self) -> list[Application]:
            all_apps = await get_all_apps_by_name()

            return [Application(app_wrapper) for app_wrapper in all_apps.values()]

        @strawberry.field
        async def application(self, app_name: str) -> Application | None:
            all_apps = await get_all_apps_by_name()

            if app_name not in all_apps:
                return None

            return Application(all_apps[app_name])

        @strawberry.field
        async def logs(
            self,
            app_name: str | None = None,
            level: LogLevel | None = None,
            since: datetime.datetime | None = None,
            limit: int = 100,
        ) -> LogConnection:
            min_level = level.value if level is not None else None
            entries = get_log_entries(app_name=app_name, min_level=min_level, limit=limit)
            if since is not None:
                entries = [e for e in entries if e.timestamp >= since]
            # Fall through to persistent history when `since` predates
            # the in-memory buffer floor (no-op when persistence is disabled).
            floor = log_floor_source() if log_floor_source is not None else None
            merged = await merge_logs_with_history(
                entries,
                floor=floor,
                app_name=app_name,
                min_level=min_level,
                since=since,
                contains=None,
                limit=limit,
            )
            return LogConnection([LogEntryType(e) for e in merged])

        @strawberry.field
        def recent_reloads(self, limit: int = 20) -> list[ReloadEventType]:
            """Newest-first recent hot-reload events."""
            if get_reload_history is None:
                return []
            return [ReloadEventType(e) for e in get_reload_history(limit)]

        @strawberry.field
        def dry_run(self) -> bool:
            """Return whether this engine is running in dry-run mode."""
            try:
                return get_main_config().dry_run
            except Exception:  # pylint: disable=broad-except
                return False

        @strawberry.field
        def entity(self, entity_id: str) -> Entity | None:
            """Get a single entity from the HassCore cache.

            Returns the cached entity state, attributes, and timestamps.
            Returns None if HA is not configured or the entity is not in the cache.
            """
            if hass_core is None:
                return None

            try:
                eid = get_type_instance_for_entity_id(entity_id)
                state = hass_core.get_state(eid)
                if state is None:
                    return None
                return Entity(
                    entity_id=str(state.entity_id),
                    state=str(state.state),
                    attributes=json.dumps(dict(state.attributes)),
                    last_changed=state.last_changed,
                    last_updated=state.last_updated,
                )
            except Exception:  # pylint: disable=broad-except
                return None

        @strawberry.field
        def entities(
            self,
            id_substring: str | None = None,
            domain: str | None = None,
        ) -> EntityConnection:
            """Query the HassCore entity cache with optional filters.

            Returns entities matching the filters:
            - id_substring: case-insensitive substring match on entity_id
            - domain: filter by domain (e.g. 'light', 'switch')

            Returns an empty list if HA is not configured.
            """
            if hass_core is None:
                return EntityConnection([])

            entities: list[Entity] = []
            id_lower = id_substring.lower() if id_substring else None

            for state in hass_core.get_all_entities():
                eid_str = str(state.entity_id)

                # Filter by id_substring
                if id_lower is not None and id_lower not in eid_str.lower():
                    continue

                # Filter by domain
                if domain is not None:
                    entity_domain = eid_str.split(".", 1)[0].lower()
                    if entity_domain != domain.lower():
                        continue

                entities.append(
                    Entity(
                        entity_id=eid_str,
                        state=str(state.state),
                        attributes=json.dumps(dict(state.attributes)),
                        last_changed=state.last_changed,
                        last_updated=state.last_updated,
                    ),
                )

            return EntityConnection(entities)

    @strawberry.type
    class RootMutation:
        @strawberry.mutation
        def shutdown(self, confirm: bool = False) -> ShutdownResult:  # noqa: FBT001, FBT002
            if not enable_shutdown_mutation:
                return ShutdownResult(success=False, message="Shutdown mutation is disabled")
            if not confirm:
                return ShutdownResult(success=False, message="confirm=true required to shut down the engine")
            if request_shutdown is None:
                return ShutdownResult(success=False, message="Shutdown callback not configured")
            request_shutdown()
            return ShutdownResult(success=True, message="Shutdown initiated")

        @strawberry.mutation
        async def reload_file(self, path: str) -> ReloadResult:
            """Hot-reload the app file at ``path``."""
            return await _run_reload(path)

        @strawberry.mutation
        async def reload_app(self, app_name: str) -> ReloadResult:
            """Hot-reload the app named ``app_name``."""
            return await _run_reload(app_name)

        @strawberry.mutation
        async def restart_app(self, app_name: str) -> RestartResult:
            """Restart a single app by name.

            Terminate + reinitialize (re-runs ``initialize()``); does not
            re-import the module. Backed by the same ``engine.restart_app`` the
            MCP ``restart_app`` tool uses.
            """
            if restart_app is None:
                return RestartResult(
                    success=False,
                    message="Restart mutation is disabled",
                    app_name=app_name,
                )
            result = await restart_app(app_name)
            status: str | None = None
            all_apps = await get_all_apps_by_name()
            wrapper = all_apps.get(app_name)
            if wrapper is not None:
                status = str(wrapper.status)
            return RestartResult(
                success=bool(getattr(result, "success", False)),
                message=str(getattr(result, "message", "")),
                app_name=app_name,
                status=status,
            )

    async def _run_reload(target: str) -> ReloadResult:
        if not enable_reload_mutation or reload_on_demand is None:
            return ReloadResult(success=False, message="Reload mutation is disabled")
        result = await reload_on_demand(target)
        event = getattr(result, "event", None)
        return ReloadResult(
            success=bool(getattr(result, "success", False)),
            message=str(getattr(result, "message", "")),
            event=ReloadEventType(event) if event is not None else None,
        )

    return strawberry.Schema(
        query=RootQuery,
        mutation=RootMutation,
        types=[
            SchedulerCallback,
            EventCallback,
            WebhookCallback,
            MqttCallback,
            CallbackInvocationType,
            ServentEntityType,
            ReloadEventType,
            AppReloadOutcomeType,
            RestartResult,
            Entity,
        ],
    )
