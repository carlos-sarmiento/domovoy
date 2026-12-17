from __future__ import annotations

import asyncio
import dataclasses
import datetime
import json
import logging
import time
import urllib.parse
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Concatenate, ParamSpec

import apscheduler
from apscheduler.events import (
    EVENT_ALL,
    EVENT_JOB_MAX_INSTANCES,
    EVENT_JOB_MISSED,
    JobExecutionEvent,
    JobSubmissionEvent,
    SchedulerEvent,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from serde.json import from_json, to_json

from domovoy.applications.types import Interval
from domovoy.core.app_infra import (
    AppStatus,
    AppWrapper,
    EventCallbackRegistration,
    MqttCallbackRegistration,
    SchedulerCallbackRegistration,
    WebhookCallbackRegistration,
)
from domovoy.core.callback_history import CallbackOutcome
from domovoy.core.configuration import get_main_config
from domovoy.core.errors import DomovoyMqttNotEnabledError, DomovoyWebhooksDisabledError
from domovoy.core.logging import (
    get_context_logger as c_logger,
)
from domovoy.core.logging import (
    get_logger,
)
from domovoy.core.services.event_listener import EventListener
from domovoy.core.services.mqtt.core import MqttCore, MqttMessageHandler
from domovoy.core.services.mqtt.matching import validate_topic_filter
from domovoy.core.services.service import DomovoyService, DomovoyServiceResources
from domovoy.core.utils import get_callback_true_class, get_callback_true_name
from domovoy.plugins.callbacks.webhook_auth import RateLimit, WebhookAuthPolicy
from domovoy.plugins.callbacks.webhook_data import (
    _CONTENT_TYPE_FORM,
    _CONTENT_TYPE_TEXT,
    AnyWebhookBody,
    AnyWebhookBodyType,
    EmptyBody,
    FormBody,
    PlainTextBody,
    RawBody,
    WebhookBody,
    WebhookData,
    WebhookRawResponse,
)

P = ParamSpec("P")
_logcore = get_logger(__name__)
_WEBHOOK_NOT_FOUND_ERROR = json.dumps({"error": "Webhook target not found"})
_WEBHOOK_NOT_AVAILABLE_ERROR = json.dumps({"error": "Webhook target is not available"})
_WEBHOOK_BODY_ERROR = json.dumps({"error": "Invalid webhook body"})
_WEBHOOK_CALLBACK_ERROR = json.dumps({"error": "Webhook callback failed"})
_WEBHOOK_RESPONSE_ERROR = json.dumps({"error": "Webhook response serialization failed"})
_WEBHOOK_METHOD_NOT_ALLOWED_ERROR = json.dumps({"error": "Method not allowed"})
_WEBHOOK_UNSUPPORTED_MEDIA_TYPE_ERROR = json.dumps({"error": "Unsupported media type"})
# Body-size and rate-limit error responses.
_WEBHOOK_BODY_TOO_LARGE_ERROR = json.dumps({"error": "Request body too large"})

# Allowed HTTP methods that may be registered.
_SUPPORTED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})


def _dataclass_default(obj: object) -> dict[str, Any]:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    msg = f"Object of type {type(obj).__name__} is not JSON serializable"
    raise TypeError(msg)


def _content_type_base(headers: Mapping[str, str]) -> str:
    """Return the base content-type without parameters (e.g. ``"application/json"``)."""
    ct = headers.get("Content-Type", "").lower()
    # Strip parameters such as "; charset=utf-8"
    return ct.split(";")[0].strip()


def _parse_webhook_body(  # noqa: PLR0911
    registration: WebhookCallbackRegistration,
    raw_body: bytes,
    headers: Mapping[str, str],
    callback_id: str,
    app_name: str,
    request_id: str | None,
    wrapper: AppWrapper,
) -> AnyWebhookBody | tuple[int, str]:
    """Parse the raw request body according to the registration's body_type.

    Returns the parsed body object, or a ``(status_code, error_json)`` tuple
    when parsing fails.
    """
    body_type = registration.body_type

    # --- EmptyBody: skip parsing entirely (GET, signal-only POSTs, etc.) ---
    if body_type is EmptyBody:
        return EmptyBody()

    # --- RawBody: deliver raw bytes, no content-type check ---
    if body_type is RawBody:
        return RawBody(raw_body)

    # --- PlainTextBody: require text/plain, decode UTF-8 ---
    if body_type is PlainTextBody:
        ct = _content_type_base(headers)
        if ct and not ct.startswith(_CONTENT_TYPE_TEXT):
            wrapper.logger.warning(
                "Webhook body content-type mismatch for callback {callback_id} app {app_name}"
                " request {request_id}: expected text/plain, got {ct!r}",
                callback_id=callback_id,
                app_name=app_name,
                request_id=request_id,
                ct=ct,
            )
            return 415, _WEBHOOK_UNSUPPORTED_MEDIA_TYPE_ERROR
        try:
            return PlainTextBody(raw_body.decode("utf-8"))
        except UnicodeDecodeError as e:
            wrapper.logger.exception(
                "Webhook body UTF-8 decode failed for callback {callback_id} app {app_name} request {request_id}",
                e,
                callback_id=callback_id,
                app_name=app_name,
                request_id=request_id,
            )
            return 400, _WEBHOOK_BODY_ERROR

    # --- FormBody subclass: require application/x-www-form-urlencoded ---
    if body_type is not None and isinstance(body_type, type) and issubclass(body_type, FormBody):
        ct = _content_type_base(headers)
        if ct and ct != _CONTENT_TYPE_FORM:
            wrapper.logger.warning(
                "Webhook body content-type mismatch for callback {callback_id} app {app_name}"
                " request {request_id}: expected application/x-www-form-urlencoded, got {ct!r}",
                callback_id=callback_id,
                app_name=app_name,
                request_id=request_id,
                ct=ct,
            )
            return 415, _WEBHOOK_UNSUPPORTED_MEDIA_TYPE_ERROR
        try:
            form_text = raw_body.decode("utf-8")
            # Aggregate repeated keys (a=1&a=2) into a list instead of last-wins,
            # so list-typed dataclass fields can be populated. A key that appears
            # once stays a scalar; the dataclass field type decides the shape.
            form_fields: dict[str, Any] = {}
            for key, value in urllib.parse.parse_qsl(form_text, keep_blank_values=True):
                if key in form_fields:
                    existing = form_fields[key]
                    if isinstance(existing, list):
                        existing.append(value)
                    else:
                        form_fields[key] = [existing, value]
                else:
                    form_fields[key] = value
            form_json = json.dumps(form_fields)
            return from_json(body_type, form_json)
        except Exception as e:
            wrapper.logger.exception(
                "Webhook form-body deserialization failed for callback {callback_id}"
                " app {app_name} request {request_id}",
                e,
                callback_id=callback_id,
                app_name=app_name,
                request_id=request_id,
            )
            return 400, _WEBHOOK_BODY_ERROR

    # --- WebhookBody (default) or bare None: JSON ---
    if (
        body_type is None
        or body_type is WebhookBody
        or (isinstance(body_type, type) and issubclass(body_type, WebhookBody))
    ):
        if body_type is None or body_type is WebhookBody:
            return WebhookBody()
        try:
            raw_body_text = raw_body.decode("utf-8") if raw_body else "{}"
            return from_json(body_type, raw_body_text or "{}")
        except Exception as e:
            wrapper.logger.exception(
                "Webhook body deserialization failed for callback {callback_id} app {app_name} request {request_id}",
                e,
                callback_id=callback_id,
                app_name=app_name,
                request_id=request_id,
            )
            return 400, _WEBHOOK_BODY_ERROR

    # Fallback: unknown body_type — treat as bare WebhookBody
    wrapper.logger.warning(
        "Unknown webhook body_type {body_type!r} for callback {callback_id} app {app_name}; using bare WebhookBody",
        body_type=body_type,
        callback_id=callback_id,
        app_name=app_name,
    )
    return WebhookBody()


def _webhook_allowed_methods_for_registration(registration: WebhookCallbackRegistration) -> list[str]:
    """Return the HTTP methods allowed for a webhook registration."""
    return registration.allowed_methods


class CallbackRegister(DomovoyService):
    __scheduling_engine: AsyncIOScheduler
    __event_listener: EventListener
    __callback_to_wrapper_mappings: dict[str, AppWrapper]
    __webhook_path_mappings: dict[str, str]
    __webhook_callback_to_wrapper: dict[str, AppWrapper]

    def __init__(
        self,
        resources: DomovoyServiceResources,
        event_listener: EventListener,
        mqtt_core: MqttCore | None = None,
    ) -> None:
        super().__init__(resources)
        self.__event_listener = event_listener
        # Engine-owned MQTT connection. None when the mqtt: config
        # block is absent; add_mqtt_callback raises DomovoyMqttNotEnabledError.
        self.__mqtt_core = mqtt_core
        self.__webhooks_enabled = resources.webhooks_enabled
        self.__callback_to_wrapper_mappings = {}
        self.__webhook_path_mappings = {}
        self.__webhook_callback_to_wrapper = {}
        self.__fire_and_forget_tasks: set[asyncio.Task[None]] = set()
        self.__stopping = False
        # A late run must run late, never be dropped. APScheduler's
        # default misfire_grace_time (1s) silently skips any run the scheduler
        # wakes up for more than a second late, so one app blocking the event
        # loop at the same phase every minute (e.g. a synchronous socket
        # connect) starved every other job due in that window, forever. Daily
        # callbacks reschedule from inside the callback, so a single missed run
        # killed them permanently. coalesce collapses a backlog into one run.
        self.__scheduling_engine = AsyncIOScheduler(
            timezone=get_main_config().timezone,
            job_defaults={"misfire_grace_time": None, "coalesce": True},
        )
        self.__scheduling_engine.add_listener(
            self.scheduler_event_logger,
            mask=EVENT_ALL,
        )
        # APScheduler's own logging is muted; scheduler_event_logger surfaces
        # the events that matter through the owning app's logger instead.
        logging.getLogger("apscheduler").setLevel(logging.CRITICAL)

    def scheduler_event_logger(self, event: SchedulerEvent) -> None:
        if event.code in (EVENT_JOB_MAX_INSTANCES, EVENT_JOB_MISSED) and isinstance(
            event,
            JobSubmissionEvent | JobExecutionEvent,
        ):
            self.__record_skipped_scheduled_run(event)
            return

        if not isinstance(event, JobExecutionEvent):
            return

        exception = event.exception
        callback_id = event.job_id

        if exception is None:
            return

        if callback_id not in self.__callback_to_wrapper_mappings:
            if self.__stopping:
                # During shutdown, jobs cancelled mid-flight emit error events
                # after their registrations are gone — expected teardown noise.
                _logcore.debug(
                    "Ignoring apscheduler exception event for unregistered callback_id {callback_id} during shutdown",
                    callback_id=callback_id,
                )
                return
            _logcore.error(
                "Received an Exception from apscheduler for a "
                "callback_id that is not registered. callback_id: {callback_id}",
                callback_id=callback_id,
            )
            return

        wrapper = self.__callback_to_wrapper_mappings[callback_id]

        callback_info = wrapper.scheduler_callbacks.get(callback_id)
        if callback_info is None:
            # Registration was cancelled between the event being dispatched and
            # us handling it — nothing more to do here.
            _logcore.debug(
                "Scheduler exception event for callback_id {callback_id} "
                "arrived after the registration was cancelled; skipping",
                callback_id=callback_id,
            )
            return

        wrapper.logger.exception(
            "Received an error for callback {callback} from apscheduler",
            exception,
            callback=get_callback_true_name(callback_info.callback),
        )

    def __record_skipped_scheduled_run(self, event: JobSubmissionEvent | JobExecutionEvent) -> None:
        # APScheduler advances next_run_time without calling the job in
        # both cases, so without this the callback looks healthy (registered,
        # next run in the future) while never running.
        wrapper = self.__callback_to_wrapper_mappings.get(event.job_id)
        registration = wrapper.scheduler_callbacks.get(event.job_id) if wrapper is not None else None
        if wrapper is None or registration is None:
            return

        if event.code == EVENT_JOB_MAX_INSTANCES:
            # A frequent job (e.g. a 1s poll) whose run legitimately takes
            # longer skips every tick it overlaps. Report the first skip of
            # each in-flight run; times_called identifies that run.
            if registration.overlap_reported_for_call == registration.times_called:
                return
            registration.overlap_reported_for_call = registration.times_called
            outcome = CallbackOutcome.SKIPPED_OVERLAP
            reason = "previous run was still running; later overlapping runs are skipped silently until it finishes"
        else:
            outcome = CallbackOutcome.SKIPPED_MISSED
            reason = "scheduler woke up past the misfire grace window"

        wrapper.logger.warning(
            "Skipped scheduled run of {callback}: {reason}",
            callback=get_callback_true_name(registration.callback),
            reason=reason,
        )
        wrapper.record_skipped_scheduled_run(event.job_id, outcome, reason)

    def start(self) -> None:
        _logcore.info("Starting Callback Register")
        self.__scheduling_engine.start()

    def stop(self) -> None:
        _logcore.info("Stopping Callback Register")
        self.__stopping = True
        self.__scheduling_engine.shutdown()

    def register_all_callbacks(
        self,
        app_wrapper: AppWrapper,
    ) -> None:
        app_wrapper.logger.trace(
            "Registering all callbacks for {app_name}",
            app_name=app_wrapper.get_app_name_for_logs(),
        )

        for registration in app_wrapper.scheduler_callbacks.values():
            if not registration.is_registered:
                self.__register_single_scheduler_callback(app_wrapper, registration)

        for registration in app_wrapper.event_callbacks.values():
            if not registration.is_registered:
                self.__register_single_event_callback(app_wrapper, registration)

        for registration in app_wrapper.webhook_callbacks.values():
            if not registration.is_registered:
                self.__register_single_webhook_callback(app_wrapper, registration)

        for registration in app_wrapper.mqtt_callbacks.values():
            if not registration.is_registered:
                self.__register_single_mqtt_callback(app_wrapper, registration)

    def __register_single_scheduler_callback(
        self,
        app_wrapper: AppWrapper,
        registration: SchedulerCallbackRegistration,
    ) -> None:
        if registration.is_registered:
            app_wrapper.logger.error(
                "Tried to re-register callback `{callback_name}` from"
                " class `{callback_class}` with id {callback_id} for app: {app_name}",
                callback_name=get_callback_true_name(registration.callback),
                callback_class=get_callback_true_class(registration.callback),
                callback_id=registration.id,
                app_name=app_wrapper.get_app_name_for_logs(),
            )
            return

        c_logger().trace(
            "Adding Callback for {app_name} with ID: {callback_id}. Callback Name: {callback_name}",
            app_name=app_wrapper.get_app_name_for_logs(),
            callback_id=registration.id,
            callback_name=registration.callback.__name__,
        )

        # Passing next_run_time=None makes APScheduler add the job
        # *paused*, so it never fires. Cron-based schedules (run_cron, run_daily
        # with days=) have no start; let the trigger compute their first run.
        start_kwargs: dict[str, Any] = {} if registration.start is None else {"next_run_time": registration.start}
        registration.job = self.__scheduling_engine.add_job(
            func=registration.callback,
            trigger=registration.trigger,
            args=[registration.id],
            id=registration.id,
            **start_kwargs,
        )

        registration.is_registered = True

    def __register_single_event_callback(
        self,
        app_wrapper: AppWrapper,
        registration: EventCallbackRegistration,
    ) -> None:
        if registration.is_registered:
            app_wrapper.logger.error(
                "Tried to re-register callback {callback_name} with id {callback_id} for app: {app_name}",
                callback_name=get_callback_true_name(registration.callback),
                callback_id=registration.id,
                app_name=app_wrapper.get_app_name_for_logs(),
            )
            return  # should throw

        c_logger().trace(
            "Adding Callback for {app_name} with ID: {registration_id}",
            app_name=app_wrapper.get_app_name_for_logs(),
            registration_id=registration.id,
        )

        self.__event_listener.add_listener(
            registration.events,
            registration.callback,
            registration.id,
        )

        registration.is_registered = True

    def __cancel_single_scheduler_callback(
        self,
        app_wrapper: AppWrapper,
        callback_id: str,
    ) -> None:
        c_logger().trace(
            "Cancelling callback with id {callback_id} for app {app_name}",
            callback_id=callback_id,
            app_name=app_wrapper.get_app_name_for_logs(),
        )

        if callback_id not in app_wrapper.scheduler_callbacks:
            c_logger().error(
                "ID {callback_id} for app {app_name} not found in the app's existing callbacks",
                callback_id=callback_id,
                app_name=app_wrapper.get_app_name_for_logs(),
            )
            return

        registration = app_wrapper.scheduler_callbacks[callback_id]

        if not registration.is_registered and app_wrapper.status != AppStatus.FAILED:
            c_logger().error(
                "Tried to cancel callback with ID {callback_id} for app {app_name}, but"
                " the callback was never registered",
                callback_id=callback_id,
                app_name=app_wrapper.get_app_name_for_logs(),
            )
            return

        try:
            self.__scheduling_engine.remove_job(registration.id)
        except apscheduler.jobstores.base.JobLookupError:  # type: ignore
            ...

        try:
            self.__callback_to_wrapper_mappings.pop(callback_id)
        except KeyError:
            ...

        registration.is_registered = False

    def __cancel_single_event_callback(
        self,
        app_wrapper: AppWrapper,
        callback_id: str,
    ) -> None:
        c_logger().trace(
            "Cancelling callback with id {callback_id} for app {app_name}",
            callback_id=callback_id,
            app_name=app_wrapper.get_app_name_for_logs(),
        )

        if callback_id not in app_wrapper.event_callbacks:
            c_logger().error(
                "Cancelling callback with id {callback_id} for app {app_name}",
                callback_id=callback_id,
                app_name=app_wrapper.get_app_name_for_logs(),
            )
            return

        registration = app_wrapper.event_callbacks[callback_id]

        if not registration.is_registered and app_wrapper.status != AppStatus.FAILED:
            c_logger().error(
                "Tried to cancel callback with ID {callback_id} for app {app_name}, but"
                " the callback was never registered",
                callback_id=callback_id,
                app_name=app_wrapper.get_app_name_for_logs(),
            )
            return

        self.__event_listener.remove_listener(callback_id, is_app_failed=app_wrapper.status == AppStatus.FAILED)
        registration.is_registered = False

    def __register_single_webhook_callback(
        self,
        app_wrapper: AppWrapper,
        registration: WebhookCallbackRegistration,
    ) -> None:
        if registration.is_registered:
            app_wrapper.logger.error(
                "Tried to re-register webhook callback {callback_name} with id {callback_id} for app: {app_name}",
                callback_name=get_callback_true_name(registration.callback),
                callback_id=registration.id,
                app_name=app_wrapper.get_app_name_for_logs(),
            )
            return

        path_key = f"{app_wrapper.app_name}/{registration.webhook_path}"

        if path_key in self.__webhook_path_mappings:
            app_wrapper.logger.error(
                "Webhook path {path_key!r} is already registered for app {app_name}; duplicate registration rejected",
                path_key=path_key,
                app_name=app_wrapper.get_app_name_for_logs(),
            )
            return

        c_logger().trace(
            "Adding Webhook Callback for {app_name} with ID: {callback_id} at path: {path_key}",
            app_name=app_wrapper.get_app_name_for_logs(),
            callback_id=registration.id,
            path_key=path_key,
        )

        self.__webhook_path_mappings[path_key] = registration.id
        self.__webhook_callback_to_wrapper[registration.id] = app_wrapper
        registration.is_registered = True

    def __cancel_single_webhook_callback(
        self,
        app_wrapper: AppWrapper,
        callback_id: str,
    ) -> None:
        c_logger().trace(
            "Cancelling webhook callback with id {callback_id} for app {app_name}",
            callback_id=callback_id,
            app_name=app_wrapper.get_app_name_for_logs(),
        )

        if callback_id not in app_wrapper.webhook_callbacks:
            c_logger().error(
                "ID {callback_id} for app {app_name} not found in the app's existing webhook callbacks",
                callback_id=callback_id,
                app_name=app_wrapper.get_app_name_for_logs(),
            )
            return

        registration = app_wrapper.webhook_callbacks[callback_id]

        if not registration.is_registered and app_wrapper.status != AppStatus.FAILED:
            c_logger().error(
                "Tried to cancel webhook callback with ID {callback_id} for app {app_name}, but"
                " the callback was never registered",
                callback_id=callback_id,
                app_name=app_wrapper.get_app_name_for_logs(),
            )
            return

        path_key = f"{app_wrapper.app_name}/{registration.webhook_path}"
        self.__webhook_path_mappings.pop(path_key, None)
        self.__webhook_callback_to_wrapper.pop(callback_id, None)
        registration.is_registered = False

    def __register_single_mqtt_callback(
        self,
        app_wrapper: AppWrapper,
        registration: MqttCallbackRegistration,
    ) -> None:
        if registration.is_registered:
            app_wrapper.logger.error(
                "Tried to re-register MQTT callback {callback_name} with id {callback_id} for app: {app_name}",
                callback_name=get_callback_true_name(registration.callback),
                callback_id=registration.id,
                app_name=app_wrapper.get_app_name_for_logs(),
            )
            return

        if self.__mqtt_core is None:
            # Guarded at add_mqtt_callback time; kept as a safety net.
            app_wrapper.logger.error(
                "Cannot register MQTT callback {callback_id}: MQTT is not configured",
                callback_id=registration.id,
            )
            return

        c_logger().trace(
            "Adding MQTT Callback for {app_name} with ID: {callback_id} on filter: {topic_filter}",
            app_name=app_wrapper.get_app_name_for_logs(),
            callback_id=registration.id,
            topic_filter=registration.topic_filter,
        )

        self.__mqtt_core.add_subscription(
            registration.id,
            registration.topic_filter,
            registration.qos,
            registration.callback,
        )
        registration.is_registered = True

    def __cancel_single_mqtt_callback(
        self,
        app_wrapper: AppWrapper,
        callback_id: str,
    ) -> None:
        c_logger().trace(
            "Cancelling MQTT callback with id {callback_id} for app {app_name}",
            callback_id=callback_id,
            app_name=app_wrapper.get_app_name_for_logs(),
        )

        if callback_id not in app_wrapper.mqtt_callbacks:
            c_logger().error(
                "ID {callback_id} for app {app_name} not found in the app's existing MQTT callbacks",
                callback_id=callback_id,
                app_name=app_wrapper.get_app_name_for_logs(),
            )
            return

        registration = app_wrapper.mqtt_callbacks[callback_id]

        if not registration.is_registered and app_wrapper.status != AppStatus.FAILED:
            c_logger().error(
                "Tried to cancel MQTT callback with ID {callback_id} for app {app_name}, but"
                " the callback was never registered",
                callback_id=callback_id,
                app_name=app_wrapper.get_app_name_for_logs(),
            )
            return

        if self.__mqtt_core is not None:
            self.__mqtt_core.remove_subscription(callback_id)
        registration.is_registered = False

    def cancel_all_callbacks(
        self,
        app_wrapper: AppWrapper,
    ) -> None:
        app_wrapper.logger.trace(
            "Cancelling all callbacks for {app_name}",
            app_name=app_wrapper.get_app_name_for_logs(),
        )

        for x in app_wrapper.scheduler_callbacks.values():
            self.__cancel_single_scheduler_callback(app_wrapper, x.id)

        app_wrapper.scheduler_callbacks.clear()

        for x in app_wrapper.event_callbacks.values():
            self.__cancel_single_event_callback(app_wrapper, x.id)

        app_wrapper.event_callbacks.clear()

        for x in app_wrapper.webhook_callbacks.values():
            self.__cancel_single_webhook_callback(app_wrapper, x.id)

        app_wrapper.webhook_callbacks.clear()

        for x in app_wrapper.mqtt_callbacks.values():
            self.__cancel_single_mqtt_callback(app_wrapper, x.id)

        app_wrapper.mqtt_callbacks.clear()

    def cancel_callback(self, app_wrapper: AppWrapper, callback_id: str) -> None:
        if callback_id.startswith("ephemeral_callback"):
            return

        if callback_id in app_wrapper.scheduler_callbacks:
            self.__cancel_single_scheduler_callback(app_wrapper, callback_id)
            app_wrapper.scheduler_callbacks.pop(callback_id)
            return

        if callback_id in app_wrapper.event_callbacks:
            self.__cancel_single_event_callback(app_wrapper, callback_id)
            app_wrapper.event_callbacks.pop(callback_id)
            return

        if callback_id in app_wrapper.webhook_callbacks:
            self.__cancel_single_webhook_callback(app_wrapper, callback_id)
            app_wrapper.webhook_callbacks.pop(callback_id)
            return

        if callback_id in app_wrapper.mqtt_callbacks:
            self.__cancel_single_mqtt_callback(app_wrapper, callback_id)
            app_wrapper.mqtt_callbacks.pop(callback_id)
            return

        c_logger().error(
            "Callback with id {callback_id} is not registered for app {app_name}",
            callback_id=callback_id,
            app_name=app_wrapper.get_app_name_for_logs(),
        )

    def add_scheduler_callback(
        self,
        app_wrapper: AppWrapper,
        callback: Callable[Concatenate[str, P], Awaitable[None]],
        trigger_value: datetime.datetime | Interval | BaseTrigger | None,
        start: datetime.datetime | None,
        reuse_callback_id: str | None = None,
    ) -> str:
        c_logger().trace(
            "Adding Scheduler Callback for app {app_name}",
            app_name=app_wrapper.get_app_name_for_logs(),
        )

        if reuse_callback_id is None:
            callback_id = f"scheduler-{uuid.uuid4().hex}"
        else:
            if reuse_callback_id not in app_wrapper.scheduler_callbacks:
                msg = f"Provided callback_id {reuse_callback_id} is not registered to this app"
                raise ValueError(msg)
            callback_id = reuse_callback_id
            # Remove the existing APScheduler job before replacing it so the
            # subsequent add_job call does not raise ConflictingIdError.
            try:
                self.__scheduling_engine.remove_job(callback_id)
            except apscheduler.jobstores.base.JobLookupError:  # type: ignore
                pass

        trigger: BaseTrigger | None = None
        if isinstance(trigger_value, datetime.datetime):
            trigger = DateTrigger(run_date=trigger_value)
        elif isinstance(trigger_value, Interval):
            # IntervalTrigger has no milliseconds parameter; fold ms into seconds
            # as a float so sub-second intervals are preserved faithfully.
            trigger = IntervalTrigger(
                days=trigger_value.days,
                hours=trigger_value.hours,
                minutes=trigger_value.minutes,
                seconds=trigger_value.seconds + trigger_value.milliseconds / 1000,  # pyright: ignore[reportArgumentType]  # stub types seconds as int; runtime accepts float
            )
        elif isinstance(trigger_value, BaseTrigger):
            # Pre-built trigger (e.g. CronTrigger from run_cron / run_daily with days=).
            trigger = trigger_value

        registration = SchedulerCallbackRegistration(
            id=callback_id,
            callback=callback,
            is_registered=False,
            trigger=trigger,
            start=start,
        )
        app_wrapper.scheduler_callbacks[callback_id] = registration

        self.__callback_to_wrapper_mappings[callback_id] = app_wrapper

        if app_wrapper.status == AppStatus.RUNNING:
            self.__register_single_scheduler_callback(app_wrapper, registration)

        return callback_id

    def add_event_callback(
        self,
        app_wrapper: AppWrapper,
        callback: Callable[P, Awaitable[None]],
        events: str | list[str],
    ) -> str:
        c_logger().trace(
            "Adding Event Callback for app {app_name}",
            app_name=app_wrapper.get_app_name_for_logs(),
        )
        callback_id = f"event-{uuid.uuid4().hex}"

        if isinstance(events, str):
            events = [events]

        registration = EventCallbackRegistration(
            id=callback_id,
            callback=callback,
            is_registered=False,
            events=events,
        )
        app_wrapper.event_callbacks[callback_id] = registration

        if app_wrapper.status == AppStatus.RUNNING:
            self.__register_single_event_callback(app_wrapper, registration)

        return callback_id

    async def publish_event(self, event: str, event_data: dict[str, str]) -> None:
        await self.__event_listener.publish_event(event, event_data)

    def add_webhook_callback(
        self,
        app_wrapper: AppWrapper,
        callback: Callable[..., Any],
        webhook_path: str,
        body_type: AnyWebhookBodyType | None,
        *,
        returns_response: bool,
        auth_policy: WebhookAuthPolicy | None = None,
        methods: list[str] | None = None,
        max_body_bytes: int | None = None,
        rate_limit: RateLimit | None = None,
    ) -> str:
        if not self.__webhooks_enabled:
            raise DomovoyWebhooksDisabledError

        # Normalise and validate allowed methods.
        if methods is None:
            allowed_methods = ["POST"]
        else:
            allowed_methods = [m.upper() for m in methods]
            unknown = set(allowed_methods) - _SUPPORTED_METHODS
            if unknown:
                app_wrapper.logger.error(
                    "Webhook callback for path {webhook_path!r} specifies unsupported methods"
                    " {unknown!r}; ignoring those methods",
                    webhook_path=webhook_path,
                    unknown=sorted(unknown),
                )
                allowed_methods = [m for m in allowed_methods if m in _SUPPORTED_METHODS]
            if not allowed_methods:
                allowed_methods = ["POST"]

        c_logger().trace(
            "Adding Webhook Callback for app {app_name} at path {webhook_path}",
            app_name=app_wrapper.get_app_name_for_logs(),
            webhook_path=webhook_path,
        )
        callback_id = f"webhook-{uuid.uuid4().hex}"

        registration = WebhookCallbackRegistration(
            id=callback_id,
            callback=callback,
            is_registered=False,
            webhook_path=webhook_path,
            body_type=body_type,
            returns_response=returns_response,
            auth_policy=auth_policy,
            allowed_methods=allowed_methods,
            max_body_bytes=max_body_bytes,
            rate_limit=rate_limit,
        )
        app_wrapper.webhook_callbacks[callback_id] = registration

        if app_wrapper.status == AppStatus.RUNNING:
            self.__register_single_webhook_callback(app_wrapper, registration)

        return callback_id

    def add_mqtt_callback(
        self,
        app_wrapper: AppWrapper,
        callback: MqttMessageHandler,
        topic_filter: str,
        *,
        qos: int = 0,
        body_type: type | None = None,
    ) -> str:
        """Register an MQTT subscription for an app.

        Raises :class:`DomovoyMqttNotEnabledError` when no ``mqtt:`` config
        block is present (mirrors the webhooks-disabled pattern), so an app
        that requires MQTT fails fast into FAILED state with a clear message.
        """
        if self.__mqtt_core is None:
            raise DomovoyMqttNotEnabledError

        # Validate eagerly so an invalid filter raises inside initialize()
        # (registration time) rather than when the app later goes RUNNING.
        validate_topic_filter(topic_filter)

        c_logger().trace(
            "Adding MQTT Callback for app {app_name} on filter {topic_filter}",
            app_name=app_wrapper.get_app_name_for_logs(),
            topic_filter=topic_filter,
        )
        callback_id = f"mqtt-{uuid.uuid4().hex}"

        registration = MqttCallbackRegistration(
            id=callback_id,
            callback=callback,
            is_registered=False,
            topic_filter=topic_filter,
            qos=qos,
            body_type=body_type,
            description=f"topic_filter={topic_filter!r}" + (f", into={body_type.__name__}" if body_type else ""),
        )
        app_wrapper.mqtt_callbacks[callback_id] = registration

        # NOTE: intentionally NOT added to __callback_to_wrapper_mappings. That
        # map is consulted only by scheduler_event_logger for apscheduler job
        # ids; MQTT ids never appear there, so inserting here was dead code that
        # also leaked (the MQTT cancel path never removed it, pinning terminated
        # AppWrappers across every subscribe/cancel/reload cycle).

        if app_wrapper.status == AppStatus.RUNNING:
            self.__register_single_mqtt_callback(app_wrapper, registration)

        return callback_id

    def webhook_has_own_auth(self, app_name: str, path: str) -> bool:
        """Return True when the webhook at ``app_name/path`` has a per-webhook auth policy.

        Used by the global bearer-token middleware to skip the global gate for
        paths that authenticate themselves independently.
        """
        path_key = f"{app_name}/{path}"
        callback_id = self.__webhook_path_mappings.get(path_key)
        if callback_id is None:
            return False
        wrapper = self.__webhook_callback_to_wrapper.get(callback_id)
        if wrapper is None:
            return False
        registration = wrapper.webhook_callbacks.get(callback_id)
        if registration is None:
            return False
        return registration.auth_policy is not None

    def webhook_allowed_methods(self, app_name: str, path: str) -> list[str]:
        """Return the HTTP methods allowed for a webhook path.

        Returns an empty list when the path is not registered.  Used by the
        webapi layer to register GET routes when the app opted in.
        """
        path_key = f"{app_name}/{path}"
        callback_id = self.__webhook_path_mappings.get(path_key)
        if callback_id is None:
            return []
        wrapper = self.__webhook_callback_to_wrapper.get(callback_id)
        if wrapper is None:
            return []
        registration = wrapper.webhook_callbacks.get(callback_id)
        if registration is None:
            return []
        return registration.allowed_methods

    def __resolve_webhook(
        self,
        app_name: str,
        path: str,
    ) -> tuple[int, str] | tuple[AppWrapper, WebhookCallbackRegistration]:
        path_key = f"{app_name}/{path}"

        if path_key not in self.__webhook_path_mappings:
            return 404, _WEBHOOK_NOT_FOUND_ERROR

        callback_id = self.__webhook_path_mappings[path_key]

        if callback_id not in self.__webhook_callback_to_wrapper:
            _logcore.error(
                "Webhook callback_id {callback_id} found in path mappings but not in wrapper mappings",
                callback_id=callback_id,
            )
            return 404, _WEBHOOK_NOT_FOUND_ERROR

        wrapper = self.__webhook_callback_to_wrapper[callback_id]
        registration = wrapper.webhook_callbacks.get(callback_id)

        if registration is None:
            wrapper.logger.error(
                "Webhook callback_id {callback_id} not found in app wrapper's webhook callbacks",
                callback_id=callback_id,
            )
            return 404, _WEBHOOK_NOT_FOUND_ERROR

        if wrapper.status != AppStatus.RUNNING:
            wrapper.logger.warning(
                "Webhook invoked for app {app_name} but app status is {status}",
                app_name=app_name,
                status=wrapper.status,
            )
            return 503, _WEBHOOK_NOT_AVAILABLE_ERROR

        return wrapper, registration

    async def invoke_webhook(  # noqa: PLR0911
        self,
        app_name: str,
        path: str,
        raw_body: bytes | str,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        *,
        request_id: str | None = None,
        method: str = "POST",
    ) -> tuple[int, str | WebhookRawResponse]:
        resolved = self.__resolve_webhook(app_name, path)
        if isinstance(resolved[0], int):
            return resolved[0], resolved[1]  # type: ignore[return-value]

        wrapper: AppWrapper = resolved[0]  # type: ignore[assignment]
        registration: WebhookCallbackRegistration = resolved[1]  # type: ignore[assignment]
        callback_id = registration.id

        # Method check — must run before auth so bad-method rejections
        # are immediate and don't touch auth logic.
        method_upper = method.upper()
        if method_upper not in registration.allowed_methods:
            wrapper.logger.warning(
                "Webhook method {method!r} not allowed for path {path!r}; allowed={allowed!r}",
                method=method_upper,
                path=path,
                allowed=registration.allowed_methods,
            )
            return 405, _WEBHOOK_METHOD_NOT_ALLOWED_ERROR

        raw_body_bytes = raw_body if isinstance(raw_body, bytes) else raw_body.encode("utf-8")

        # Body-size check — runs BEFORE auth so oversized bodies
        # are rejected immediately without leaking body content through HMAC
        # computation or other auth logic.
        if registration.max_body_bytes is not None and len(raw_body_bytes) > registration.max_body_bytes:
            wrapper.logger.warning(
                "Webhook body too large for path {path!r}: {size} bytes exceeds limit of {limit} bytes",
                path=path,
                size=len(raw_body_bytes),
                limit=registration.max_body_bytes,
            )
            return 413, _WEBHOOK_BODY_TOO_LARGE_ERROR

        # Per-webhook auth check — runs BEFORE body deserialization
        # so HMAC verification sees the raw bytes exactly as the sender computed
        # the signature.  A registered policy bypasses the global bearer gate for
        # this path (the gate already ran at the middleware level and was
        # short-circuited for unauthenticated paths; per-webhook policy is an
        # independent, narrower check).
        if registration.auth_policy is not None:
            auth_result = registration.auth_policy.check(
                headers,
                query,
                raw_body_bytes,
                path,
            )
            if auth_result is not None:
                status_code, error_body = auth_result
                wrapper.logger.warning(
                    "Webhook auth failed for path {path!r} (policy={policy}): status={status}",
                    path=path,
                    policy=type(registration.auth_policy).__name__,
                    status=status_code,
                )
                return status_code, error_body

        # Rate-limit check — runs AFTER auth (so unauthenticated
        # requests never consume rate-limit slots) but BEFORE body parse (so
        # rejected requests incur minimal work).
        if registration.rate_limit is not None:
            retry_after = registration.rate_limit.check(time.monotonic())
            if retry_after is not None:
                wrapper.logger.warning(
                    "Webhook rate limit exceeded for path {path!r}; retry after {retry_after:.1f}s",
                    path=path,
                    retry_after=retry_after,
                )
                return 429, json.dumps({"error": "Too Many Requests", "retry_after": round(retry_after, 1)})

        # Body parsing dispatched by body_type class.
        body = _parse_webhook_body(
            registration,
            raw_body_bytes,
            headers,
            callback_id,
            app_name,
            request_id,
            wrapper,
        )
        if isinstance(body, tuple):
            # _parse_webhook_body returns (status, error) on parse failure
            return body

        webhook_data = WebhookData(
            path=path,
            headers=headers,  # type: ignore[arg-type]
            query=query,  # type: ignore[arg-type]
            raw_body=raw_body_bytes,
        )

        registration.times_called += 1
        registration.last_call_datetime = datetime.datetime.now(
            tz=get_main_config().get_timezone(),
        )

        if registration.returns_response:
            return await self.__invoke_webhook_with_response(
                registration,
                wrapper,
                callback_id,
                body,
                webhook_data,
                request_id,
            )

        self.__fire_and_forget_tasks.add(
            task := asyncio.create_task(
                self.__invoke_webhook_fire_and_forget(
                    registration,
                    wrapper,
                    callback_id,
                    body,
                    webhook_data,
                    request_id,
                ),
            ),
        )
        task.add_done_callback(self.__fire_and_forget_tasks.discard)
        return 204, ""

    async def __invoke_webhook_with_response(  # noqa: PLR0911
        self,
        registration: WebhookCallbackRegistration,
        wrapper: AppWrapper,
        callback_id: str,
        body: AnyWebhookBody,
        webhook_data: WebhookData,
        request_id: str | None,
    ) -> tuple[int, str | WebhookRawResponse]:
        try:
            result = await registration.callback(body, webhook_data)
        except Exception as e:
            registration.last_error_datetime = datetime.datetime.now(
                tz=get_main_config().get_timezone(),
            )
            wrapper.logger.exception(
                "Error in webhook callback {callback_id} app {app_name} request {request_id}",
                e,
                callback_id=callback_id,
                app_name=wrapper.get_app_name_for_logs(),
                request_id=request_id,
            )
            return 500, _WEBHOOK_CALLBACK_ERROR

        if result is None:
            return 204, ""

        if isinstance(result, WebhookRawResponse):
            return 200, result

        if isinstance(result, str):
            return 200, result

        try:
            return 200, to_json(result)
        except Exception:
            wrapper.logger.trace(
                "serde to_json failed for webhook response, falling back to json.dumps",
            )

        try:
            return 200, json.dumps(result, default=_dataclass_default)
        except Exception as e:
            wrapper.logger.exception(
                "Webhook response serialization failed for callback {callback_id} app {app_name} request {request_id}",
                e,
                callback_id=callback_id,
                app_name=wrapper.get_app_name_for_logs(),
                request_id=request_id,
            )
            return 500, _WEBHOOK_RESPONSE_ERROR

    async def __invoke_webhook_fire_and_forget(
        self,
        registration: WebhookCallbackRegistration,
        wrapper: AppWrapper,
        callback_id: str,
        body: AnyWebhookBody,
        webhook_data: WebhookData,
        request_id: str | None,
    ) -> None:
        try:
            await registration.callback(body, webhook_data)
        except Exception as e:
            registration.last_error_datetime = datetime.datetime.now(
                tz=get_main_config().get_timezone(),
            )
            wrapper.logger.exception(
                "Error in webhook callback {callback_id} app {app_name} request {request_id}",
                e,
                callback_id=callback_id,
                app_name=wrapper.get_app_name_for_logs(),
                request_id=request_id,
            )
