from __future__ import annotations

import asyncio
import datetime
import inspect
import time
import traceback
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Concatenate, ParamSpec, TypeVar

from apscheduler.job import Job
from apscheduler.triggers.base import BaseTrigger

from domovoy.applications import AppBase, AppConfigBase, EmptyAppConfig
from domovoy.core.callback_history import (
    CallbackHistory,
    CallbackInvocation,
    CallbackOutcome,
    truncate_repr,
    truncate_text,
)
from domovoy.core.configuration import CallbackHistoryConfig, get_main_config
from domovoy.core.context import (
    context_callback_id,
    context_logger,
    inside_log_callback,
)
from domovoy.core.errors import (
    DomovoyError,
    DomovoyLogOnlyOnDebugWhenUncaughtError,
    DomovoyUnknownPluginError,
)
from domovoy.core.logging import LoggerAdapterWithTrace, get_logger, get_logger_for_app
from domovoy.core.mcp_actions import (
    AppActionError,
    build_params_from_dataclass,
    dataclass_to_json_schema,
)
from domovoy.core.services.history import get_history_persistence
from domovoy.core.utils import set_callback_true_information
from domovoy.plugins.plugins import AppPlugin

if TYPE_CHECKING:
    from domovoy.plugins.callbacks.webhook_auth import RateLimit, WebhookAuthPolicy
    from domovoy.plugins.callbacks.webhook_data import AnyWebhookBodyType

TConfig = TypeVar("TConfig", bound=AppConfigBase, contravariant=True)
P = ParamSpec("P")

T = TypeVar("T", bound=AppPlugin)
_logcore = get_logger(__name__)

TStrOrInt = TypeVar("TStrOrInt", bound=int | str)


class EmptyAppBase(AppBase[EmptyAppConfig]):
    def __init__(self) -> None: ...

    async def initialize(self) -> None:
        raise NotImplementedError("EmptyAppBase Cannot be used")

    async def finalize(self) -> None:
        raise NotImplementedError("EmptyAppBase Cannot be used")


@dataclass(kw_only=True)
class CallbackRegistration:
    id: str
    callback: Callable
    is_registered: bool
    times_called: int = 0
    last_call_datetime: datetime.datetime | None = None
    last_error_datetime: datetime.datetime | None = None
    # Optional human-readable description of listener filters /
    # pending stable-state timers, surfaced by GraphQL and MCP so an operator can
    # see "to='on', for_=5m (pending)" without reading the app source. Set by the
    # listener wrapper after registration and mutated as for_ timers arm/disarm.
    description: str | None = None
    # Bounded per-callback invocation history. Lazily sized from
    # config on first record via AppWrapper.__get_history so the maxlen tracks
    # callback_history.per_callback_size without threading config through every
    # registration constructor.
    history: CallbackHistory | None = None


@dataclass(kw_only=True)
class SchedulerCallbackRegistration(CallbackRegistration):
    trigger: BaseTrigger | None
    start: datetime.datetime | None
    job: Job | None = None
    # `times_called` of the in-flight run whose overlap was last
    # reported, so a long run of a frequent job is reported once, not per tick.
    overlap_reported_for_call: int | None = None


@dataclass(kw_only=True)
class EventCallbackRegistration(CallbackRegistration):
    events: list[str]


@dataclass(kw_only=True)
class WebhookCallbackRegistration(CallbackRegistration):
    webhook_path: str
    body_type: AnyWebhookBodyType | None
    returns_response: bool
    # Optional per-webhook auth policy (BearerToken, QueryToken,
    # HmacSha256).  None means "fall through to the global gate".
    auth_policy: WebhookAuthPolicy | None = None
    # Allowed HTTP methods.  Defaults to ["POST"] for backwards
    # compatibility.  The webapi layer registers GET alongside POST when GET is
    # included; other methods are validated at registration time.
    allowed_methods: list[str] = field(default_factory=lambda: ["POST"])
    # Optional body-size cap.  When set, bodies larger than this
    # many bytes are rejected with 413 before auth runs.
    max_body_bytes: int | None = None
    # Optional per-registration sliding-window rate limiter.
    # When set, requests that exceed the configured rate are rejected with 429
    # after auth passes.  State resets on app reload (fresh instance each time).
    rate_limit: RateLimit | None = None


@dataclass(kw_only=True)
class MqttCallbackRegistration(CallbackRegistration):
    """One MQTT subscription registered via ``self.mqtt.listen()``.

    ``topic_filter`` may contain MQTT wildcards (``+`` / ``#``); ``body_type``
    is the optional pyserde dataclass passed as ``into=`` for typed payload
    parsing (``None`` means raw string delivery).
    """

    topic_filter: str
    qos: int = 0
    body_type: type | None = None


@dataclass(kw_only=True)
class AppActionRegistration(CallbackRegistration):
    """One app-exposed action, registered via ``meta.expose_mcp_action``.

    Subclasses ``CallbackRegistration`` so it reuses the callback invocation-history
    plumbing (``times_called``, ``last_call_datetime``, ``last_error_datetime``,
    and the bounded ``history`` ring) for free. ``params_type`` is an optional
    ``@dataclass`` used to generate the advertised JSON schema and validate
    incoming args; ``params_schema`` is the pre-computed schema.
    """

    name: str
    params_type: type | None = None
    params_schema: dict[str, Any] = field(
        default_factory=lambda: {"type": "object", "properties": {}, "additionalProperties": False},
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "params_schema": self.params_schema,
        }


class AppStatus(StrEnum):
    CREATED = "created"
    INITIALIZING = "initializing"
    RUNNING = "running"
    FAILED = "failed"
    FINALIZING = "finalizing"
    TERMINATED = "terminated"


@dataclass(frozen=True)
class AppActionResult:
    success: bool
    message: str


@dataclass
class AppWrapper:
    config: AppConfigBase
    app_name: str
    filepath: str
    module_name: str
    class_name: str
    status: AppStatus
    logging_config_name: str
    app_name_for_logs: str
    logger: LoggerAdapterWithTrace[Any] = field(init=False)
    app: AppBase[Any] = field(default_factory=EmptyAppBase)
    scheduler_callbacks: dict[str, SchedulerCallbackRegistration] = field(
        default_factory=dict,
    )
    event_callbacks: dict[str, EventCallbackRegistration] = field(default_factory=dict)
    webhook_callbacks: dict[str, WebhookCallbackRegistration] = field(default_factory=dict)
    # MQTT subscriptions registered via self.mqtt.listen(). Tracked
    # like every other callback kind so stats, history, cancellation, reload
    # cleanup, GraphQL, and MCP list_callbacks all work unchanged.
    mqtt_callbacks: dict[str, MqttCallbackRegistration] = field(default_factory=dict)
    # Opt-in app actions exposed to MCP agents via
    # meta.expose_mcp_action(...). Keyed by action name (unique per app). Because
    # a fresh AppWrapper is built on every app start, these are naturally cleared
    # on termination / hot reload — no separate cleanup hook is required.
    app_actions: dict[str, AppActionRegistration] = field(default_factory=dict)
    plugins: dict[type, dict[str, AppPlugin]] = field(default_factory=dict)
    # Reference to the TasksPlugin so the engine can cancel all
    # owned background tasks during termination/reload.  Set by the engine
    # immediately after the plugin is registered; None before that point.
    tasks_plugin: AppPlugin | None = field(default=None)
    # Event-loop stalls attributed to this app instance.
    event_loop_blocks: int = 0
    event_loop_blocked_seconds: float = 0.0

    def __post_init__(self) -> None:
        self.logger = get_logger_for_app(
            self.logging_config_name,
            self.app_name_for_logs,
            str(id(self)),
        )

    def get_app_name_for_logs(self) -> str:
        return self.app_name_for_logs

    def get_pluginx(self, plugin_type: type[T], name: str | None = None) -> T:
        plugin = self.get_plugin(plugin_type, name)

        if plugin is None:
            msg = f"Unknown plugin of type: {plugin_type}"
            raise DomovoyUnknownPluginError(
                msg,
            )

        return plugin

    def get_plugin(self, plugin_type: type[T], name: str | None = None) -> T | None:
        if plugin_type not in self.plugins:
            return None

        plugins = self.plugins[plugin_type]

        if name is not None:
            if name not in plugins:
                return None

            return plugins[name]  # type: ignore[generaltypeissues]

        total_plugins = len(plugins)

        if total_plugins == 0:
            msg = f"There are no plugins registered for type {plugin_type.__name__}"
            raise DomovoyError(msg)
        if total_plugins >= 2:
            msg = (
                f"There are multiple plugins registered for type {plugin_type.__name__}."
                " You need to include the name of the plugin instance you require"
            )
            raise DomovoyError(msg)

        return next(iter(plugins.values()))  # type: ignore[generaltypeissues]

    def register_plugin(self, plugin: AppPlugin, name: str) -> None:
        plugin_type = type(plugin)
        self.logger.trace(
            "Registering plugin of type {plugin_type} with name {name}",
            plugin_type=plugin_type,
            name=name,
        )
        if plugin_type not in self.plugins:
            self.plugins[plugin_type] = {}

        self.plugins[plugin_type][name] = plugin

    def prepare_all_plugins(self) -> None:
        for plugin_group in self.plugins.values():
            for p in plugin_group.values():
                p.prepare()

        for plugin_group in self.plugins.values():
            for p in plugin_group.values():
                p.post_prepare()

    def handle_exception_and_logging(
        self,
        true_callback: Callable,
    ) -> Callable[
        [Callable[Concatenate[TStrOrInt, P], Coroutine[Any, Any, None]]],
        Callable[Concatenate[TStrOrInt, P], Coroutine[Any, Any, None]],
    ]:
        def inner_handle_exception_and_logging(
            func: Callable[Concatenate[TStrOrInt, P], Coroutine[Any, Any, None]],
        ) -> Callable[Concatenate[TStrOrInt, P], Coroutine[Any, Any, None]]:
            async def wrapper(
                callback_id: TStrOrInt,
                *args: P.args,
                **kwargs: P.kwargs,
            ) -> None:
                logger = _logcore if inside_log_callback.get() else self.logger

                if self.status != AppStatus.RUNNING:
                    logger.warning(
                        "Tried to call {function_name} on app `{app_name}` when app's status was `{status}`."
                        " -- args: {pargs} -- kwargs: {pkwargs}",
                        app_name=self.get_app_name_for_logs(),
                        status=self.status,
                        function_name=func.__name__,
                        pargs=args,
                        pkwargs=kwargs,
                    )
                    # The "why didn't it fire?" answer. Persist the
                    # skip as a history record instead of letting it vanish into
                    # the log stream.
                    self.__record_skipped_not_running(callback_id, args, kwargs)
                    return

                context_logger.set(logger)
                context_callback_id.set(callback_id)

                logger.trace(
                    "Calling {function_name} -- args: {pargs} -- kwargs: {pkwargs}",
                    function_name=func.__name__,
                    pargs=args,
                    pkwargs=kwargs,
                )

                try:
                    await func(callback_id, *args, **kwargs)

                except asyncio.CancelledError as e:
                    # Honor the cancellation contract: log at trace, then re-raise
                    # so the awaiting task (e.g. the shutdown path in app.py) sees
                    # the cancellation instead of a "successful" completion.
                    logger.trace(
                        "Cancelled Loop error for {app_name}",
                        e,
                        app_name=self.get_app_name_for_logs(),
                    )
                    raise

                except DomovoyLogOnlyOnDebugWhenUncaughtError as e:
                    logger.trace(
                        "Debug Log only Uncaught Exception",
                        e,
                        exc_info=True,
                    )

                except Exception as e:
                    logger.exception(
                        "Uncaught Exception in: {app_name}",
                        e,
                        app_name=self.get_app_name_for_logs(),
                    )

            set_callback_true_information(wrapper, true_callback)

            return wrapper

        set_callback_true_information(inner_handle_exception_and_logging, true_callback)
        return inner_handle_exception_and_logging

    def find_callback_registration(self, callback_id: str) -> CallbackRegistration | None:
        """Public lookup for a callback registration across all kinds.

        Used by the GraphQL/MCP invocation-history surfaces.
        """
        return self.__get_callback_registration(callback_id)

    # ------------------------------------------------------------------
    # Opt-in app actions exposed to MCP agents
    # ------------------------------------------------------------------

    def register_action(
        self,
        name: str,
        callback: Callable[..., Any],
        *,
        description: str,
        params: type | None = None,
    ) -> None:
        """Register an opt-in action callable for MCP invocation.

        ``name`` must be unique within the app. ``params`` is an optional
        ``@dataclass`` used to generate the advertised JSON schema and to
        validate incoming args. Called from ``MetaPlugin.expose_mcp_action``.
        """
        if not name or not name.strip():
            msg = "action name must be a non-empty string"
            raise DomovoyError(msg)
        if name in self.app_actions:
            msg = f"action {name!r} is already registered for app {self.app_name!r}"
            raise DomovoyError(msg)

        params_schema = dataclass_to_json_schema(params) if params is not None else None
        registration = AppActionRegistration(
            id=self.__action_callback_id(name),
            callback=callback,
            is_registered=True,
            name=name,
            description=description,
            params_type=params,
        )
        if params_schema is not None:
            registration.params_schema = params_schema
        self.app_actions[name] = registration

    def list_action_registrations(self) -> list[AppActionRegistration]:
        """Return the actions this app has exposed to MCP."""
        return list(self.app_actions.values())

    def __action_callback_id(self, name: str) -> str:
        # Prefix so __get_callback_registration can resolve it back to the action
        # registration and callback history / times_called instrumentation attaches.
        return f"action-{name}"

    async def invoke_action(self, name: str, args: dict[str, Any]) -> Any:  # noqa: ANN401
        """Invoke an exposed app action by name.

        The callback runs through ``instrument_app_callback`` so it participates
        in callback history, honors the RUNNING guard, and any exception is
        recorded and re-raised (the MCP layer turns it into a structured error).
        Returns the callback's return value (JSON-serialized by the caller).

        Raises ``AppActionError`` (code ``unknown_action``) when the action is
        not registered, or (code ``invalid_params``) when args fail validation.
        """
        registration = self.app_actions.get(name)
        if registration is None:
            msg = f"unknown action {name!r} for app {self.app_name!r}"
            raise AppActionError(msg, code="unknown_action")

        if registration.params_type is not None:
            params_obj = build_params_from_dataclass(registration.params_type, args)
            call_kwargs: dict[str, Any] = {"params": params_obj}
        else:
            call_kwargs = dict(args)

        # Capture the return value: instrument_app_callback discards it, so wrap
        # the callback in a closure that stashes the result. This keeps history
        # instrumentation while still surfacing the action's output.
        captured: dict[str, Any] = {}
        target_callback = registration.callback

        async def _runner(**kwargs: Any) -> None:  # noqa: ANN401
            result = target_callback(**kwargs)
            if inspect.isawaitable(result):
                result = await result
            captured["result"] = result

        instrumented = self.instrument_app_callback(_runner)
        await instrumented(registration.id, **call_kwargs)
        return captured.get("result")

    def get_callback_history(self, callback_id: str, limit: int | None = None) -> list[CallbackInvocation]:
        """Return newest-first invocation records for one callback.

        Empty list when the callback is unknown or has no recorded history.
        """
        registration = self.__get_callback_registration(callback_id)
        if registration is None or registration.history is None:
            return []
        return registration.history.recent(limit)

    def __get_callback_registration(  # noqa: PLR0911
        self,
        callback_id: str | int,
    ) -> CallbackRegistration | None:
        if isinstance(callback_id, int):
            return None

        if callback_id.startswith("event-"):
            return self.event_callbacks.get(callback_id, None)

        if callback_id.startswith("scheduler-"):
            return self.scheduler_callbacks.get(callback_id, None)

        if callback_id.startswith("webhook-"):
            return self.webhook_callbacks.get(callback_id, None)

        if callback_id.startswith("mqtt-"):
            # MQTT subscription registrations.
            return self.mqtt_callbacks.get(callback_id, None)

        if callback_id.startswith("action-"):
            # Map "action-<name>" back to its AppActionRegistration so
            # callback history and times_called instrumentation attach to it.
            return self.app_actions.get(callback_id.removeprefix("action-"), None)

        if callback_id.startswith("ephemeral_callback"):
            return None

        self.logger.error(
            "Tried to load invalid callback_id `{callback_id}` from callback registrations",
            callback_id=callback_id,
        )
        return None

    TReturn = TypeVar("TReturn")

    def instrument_app_callback(
        self,
        callback: Callable[P, None | Awaitable[None]],
    ) -> Callable[Concatenate[str | int, P], Awaitable[None]]:
        async def instrumented_call(
            callback_id: str | int,
            *args: P.args,
            **kwargs: P.kwargs,
        ) -> None:
            if self.status != AppStatus.RUNNING:
                # The app was torn down between the RUNNING guard in
                # handle_exception_and_logging and this task's first slice.
                # Do not run the callback against a finalized app.
                self.logger.warning(
                    "Skipping callback for app `{app_name}` because its status is `{status}`, not RUNNING",
                    app_name=self.get_app_name_for_logs(),
                    status=self.status,
                )
                self.__record_skipped_not_running(callback_id, args, kwargs)
                return

            self.__callback_called(callback_id)
            # Monotonic clock for duration; wall clock for the record
            # timestamp (see __record_invocation).
            started = time.perf_counter()

            try:
                result = callback(*args, **kwargs)

                if inspect.isawaitable(result):
                    await result

            except Exception as exc:
                self.__callback_failed(callback_id)
                self.__record_invocation(
                    callback_id,
                    CallbackOutcome.ERROR,
                    args=args,
                    kwargs=kwargs,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    exc=exc,
                )
                raise

            self.__record_invocation(
                callback_id,
                CallbackOutcome.OK,
                args=args,
                kwargs=kwargs,
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )

        return instrumented_call

    def __callback_called(self, callback_id: str | int) -> None:
        registration = self.__get_callback_registration(callback_id)

        if registration:
            registration.times_called += 1
            registration.last_call_datetime = datetime.datetime.now(tz=get_main_config().get_timezone())

    def __callback_failed(self, callback_id: str | int) -> None:
        registration = self.__get_callback_registration(callback_id)

        if registration:
            registration.last_error_datetime = datetime.datetime.now(tz=get_main_config().get_timezone())

    # ------------------------------------------------------------------
    # Invocation history capture
    # ------------------------------------------------------------------

    def __get_history_config(self) -> CallbackHistoryConfig:
        # get_main_config() can raise before config is set (e.g. some unit
        # tests). Fall back to defaults so instrumentation never breaks a
        # callback.
        try:
            return get_main_config().callback_history
        except Exception:
            return CallbackHistoryConfig()

    def __get_or_create_history(
        self,
        registration: CallbackRegistration,
        cfg: CallbackHistoryConfig,
    ) -> CallbackHistory:
        if registration.history is None:
            registration.history = CallbackHistory(maxlen=cfg.per_callback_size)
        return registration.history

    def __total_history_records(self) -> int:
        total = 0
        for registry in (self.scheduler_callbacks, self.event_callbacks, self.webhook_callbacks, self.mqtt_callbacks):
            for reg in registry.values():
                if reg.history is not None:
                    total += len(reg.history)
        return total

    def __enforce_total_cap(self, cfg: CallbackHistoryConfig) -> None:
        if cfg.max_total_records <= 0:
            return
        # Cheap guard: evict oldest records from the fullest callbacks until we
        # are back under the engine-wide cap. Runs only when over budget.
        while self.__total_history_records() > cfg.max_total_records:
            fullest: CallbackHistory | None = None
            for registry in (
                self.scheduler_callbacks,
                self.event_callbacks,
                self.webhook_callbacks,
                self.mqtt_callbacks,
            ):
                for reg in registry.values():
                    hist = reg.history
                    if hist is not None and len(hist) > 0 and (fullest is None or len(hist) > len(fullest)):
                        fullest = hist
            if fullest is None:
                return
            fullest.records.popleft()

    def __build_trigger_summary(
        self,
        callback_id: str | int,
        cfg: CallbackHistoryConfig,
    ) -> str:
        # Kind is derivable from the callback_id prefix; keep it human-readable
        # and cheap. Full trigger args live in `payload` when capture is on.
        return truncate_repr(callback_id, cfg.payload_max_chars)

    def __build_payload(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        cfg: CallbackHistoryConfig,
    ) -> str | None:
        if not cfg.capture_payload:
            return None
        # Compose a single repr string capped as a whole so one big arg can't
        # blow the budget.
        return truncate_repr({"args": args, "kwargs": kwargs}, cfg.payload_max_chars)

    def __record_skipped_not_running(
        self,
        callback_id: str | int,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        self.__record_invocation(
            callback_id,
            CallbackOutcome.SKIPPED_NOT_RUNNING,
            args=args,
            kwargs=kwargs,
            skip_reason=f"app status was `{self.status}`, not `{AppStatus.RUNNING}`",
        )

    def record_skipped_filtered(
        self,
        callback_id: str | int,
        reason: str,
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
    ) -> None:
        """Record a ``SKIPPED_FILTERED`` history entry.

        Called by the listener wrapper when a ``to=`` / ``from_=`` filter rejects
        a transition, when a ``for_=`` stable-state timer is cancelled because
        the value changed away before it expired, or when a rate control
        (``debounce=`` coalescing a superseded transition, ``throttle=`` /
        ``cooldown=`` suppressing one inside an open window) drops a transition
        that had already passed filtering. Unlike a real invocation this
        does NOT touch ``times_called`` — filtered-out transitions are, by
        definition, not invocations — it only leaves a breadcrumb in the history
        ring so an operator can answer "why didn't this fire?".
        """
        self.__record_invocation(
            callback_id,
            CallbackOutcome.SKIPPED_FILTERED,
            args=args,
            kwargs=kwargs or {},
            skip_reason=reason,
        )

    def record_skipped_scheduled_run(
        self,
        callback_id: str | int,
        outcome: CallbackOutcome,
        reason: str,
    ) -> None:
        """Record a scheduler-side skip.

        The scheduler never called the callback, so ``times_called`` is not
        touched; this only leaves the "why didn't it fire?" breadcrumb.
        """
        self.__record_invocation(callback_id, outcome, args=(), kwargs={}, skip_reason=reason)

    def __record_invocation(
        self,
        callback_id: str | int,
        outcome: CallbackOutcome,
        *,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        duration_ms: float | None = None,
        exc: BaseException | None = None,
        skip_reason: str | None = None,
    ) -> None:
        # Instrumentation must never break the callback it observes.
        try:
            cfg = self.__get_history_config()
            if not cfg.enabled:
                return

            registration = self.__get_callback_registration(callback_id)
            if registration is None:
                # Ephemeral / int callbacks have no registration to attach to.
                return

            history = self.__get_or_create_history(registration, cfg)

            exception_repr: str | None = None
            traceback_tail: str | None = None
            if exc is not None:
                exception_repr = truncate_repr(exc, cfg.payload_max_chars)
                tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                traceback_tail = truncate_text(tb, cfg.traceback_tail_max_chars)

            record = CallbackInvocation(
                timestamp=datetime.datetime.now(tz=get_main_config().get_timezone()),
                callback_id=str(callback_id),
                outcome=outcome,
                duration_ms=duration_ms,
                trigger_summary=self.__build_trigger_summary(callback_id, cfg),
                payload=self.__build_payload(args, kwargs, cfg),
                exception_repr=exception_repr,
                traceback_tail=traceback_tail,
                skip_reason=skip_reason,
            )
            history.append(record)
            self.__enforce_total_cap(cfg)
            # Also persist (write-behind) when enabled. The singleton
            # is None unless history_persistence is configured on; record_* only
            # enqueues (never touches SQLite) so the hot path stays cheap.
            persistence = get_history_persistence()
            if persistence is not None:
                persistence.record_callback_invocation(self.app_name, record)
        except Exception as e:
            _logcore.debug("Failed to record callback invocation history: {err}", err=str(e))
