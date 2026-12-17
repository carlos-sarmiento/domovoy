from __future__ import annotations

import asyncio
import datetime
import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from enum import Enum
from typing import TYPE_CHECKING, Any, Concatenate, Literal, ParamSpec, TypeVar
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from astral.location import Location
from dateutil.parser import parse

from domovoy.applications.types import Interval, Retry, to_interval
from domovoy.core.configuration import get_main_config
from domovoy.core.context import context_logger
from domovoy.core.errors import DomovoySchedulerError
from domovoy.core.logging import get_logger
from domovoy.core.utils import (
    get_callback_class,
    get_callback_name,
    get_callback_true_name,
    get_datetime_now_with_config_timezone,
    set_callback_true_information,
)
from domovoy.plugins import hass
from domovoy.plugins.callbacks.conditions import Condition, WhenSpec, _normalize_when, evaluate_when
from domovoy.plugins.callbacks.entity_listener_callbacks import EntityListenerCallback
from domovoy.plugins.callbacks.event_listener_callbacks import EventListenerCallback
from domovoy.plugins.callbacks.listener_filters import FilterSpec, ListenerFilter
from domovoy.plugins.callbacks.poll_into import DEFAULT_POLL_ERROR_POLICY, PollErrorPolicy, PollTarget
from domovoy.plugins.callbacks.timer_handle import TimerHandle
from domovoy.plugins.callbacks.webhook_auth import RateLimit, WebhookAuthPolicy
from domovoy.plugins.callbacks.webhook_callbacks import WebhookCallback
from domovoy.plugins.callbacks.webhook_data import AnyWebhookBodyType, WebhookBody, WebhookData, WebhookResponseValue
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
from domovoy.plugins.hass.entity_group import EntityGroup
from domovoy.plugins.hass.events import HassEvent, parse_event_or_none
from domovoy.plugins.hass.types import EntityID, HassValue
from domovoy.plugins.plugins import AppPlugin

if TYPE_CHECKING:
    from domovoy.core.app_infra import AppWrapper
    from domovoy.core.services.callback_register import CallbackRegister
    from domovoy.plugins.callbacks.state_machine import StateMachine

P = ParamSpec("P")
T = TypeVar("T")
TypedHassEvent = TypeVar("TypedHassEvent", bound=HassEvent)

SunEvents = Literal["dawn", "sunrise", "noon", "sunset", "dusk"]

# Weekday names accepted by run_daily(days=...) and the APScheduler
# day_of_week field.  Both abbreviated (mon) and numeric (0=mon) forms are valid.
# APScheduler CronTrigger accepts these strings directly in day_of_week.
WeekdayName = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

_logcore = get_logger(__name__)

# Module-level default Interval singletons for calendar scheduling (avoids B008).
_CALENDAR_HA_LOOKAHEAD_DEFAULT = Interval(hours=24)
_CALENDAR_ICS_LOOKAHEAD_DEFAULT = Interval(days=7)
_CALENDAR_REFRESH_DEFAULT = Interval(minutes=30)

# Type alias for the dedup key used in calendar scheduling methods.
_CalendarDedupeKey = tuple[object, ...]

# APScheduler day_of_week values: 0=monday ... 6=sunday (same as Python's weekday()).
_WEEKDAY_ALIASES: dict[str, str] = {
    "monday": "mon",
    "tuesday": "tue",
    "wednesday": "wed",
    "thursday": "thu",
    "friday": "fri",
    "saturday": "sat",
    "sunday": "sun",
    # numeric aliases (Python weekday() convention)
    "0": "mon",
    "1": "tue",
    "2": "wed",
    "3": "thu",
    "4": "fri",
    "5": "sat",
    "6": "sun",
}


def _normalize_weekday(day: str) -> str:
    """Return the 3-letter weekday abbreviation APScheduler expects.

    Accepts abbreviated names (``mon``), full names (``monday``), and numeric
    strings (``0``-``6``, Monday=0).  Raises ``DomovoySchedulerError`` for
    anything else.
    """
    lower = day.strip().lower()
    # Already a 3-letter abbreviation recognised by APScheduler?
    known = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
    if lower in known:
        return lower
    if lower in _WEEKDAY_ALIASES:
        return _WEEKDAY_ALIASES[lower]
    msg = (
        f"Unknown weekday name: {day!r}. "
        "Use a 3-letter abbreviation (mon, tue, wed, thu, fri, sat, sun), "
        "a full English name, or a numeric value 0-6 (Monday=0)."
    )
    raise DomovoySchedulerError(msg)


def _build_daily_cron_trigger(
    target_time: datetime.time,
    days: Sequence[str] | str,
    tz: ZoneInfo,
) -> CronTrigger:
    """Build a CronTrigger for daily scheduling with optional weekday filtering.

    Uses APScheduler's ``day_of_week`` field so excluded days are never
    scheduled at all (no wake-and-self-filter pattern).
    """
    if isinstance(days, str):
        normalized_days: list[str] = [_normalize_weekday(d) for d in days.split(",")]
    else:
        normalized_days = [_normalize_weekday(d) for d in days]

    day_of_week_expr = ",".join(normalized_days)
    return CronTrigger(
        day_of_week=day_of_week_expr,
        hour=target_time.hour,
        minute=target_time.minute,
        second=target_time.second,
        timezone=tz,
    )


def _get_config_zoneinfo() -> ZoneInfo:
    """Return the configured timezone as a stdlib ``zoneinfo.ZoneInfo``.

    ``get_main_config().get_timezone()`` returns a ``pytz`` zone whose
    ``.localize`` / ``.replace`` behaviour is the source of the DST scheduling
    bugs. Scheduling math here standardizes on ``ZoneInfo``, which attaches
    correctly via ``datetime.replace(tzinfo=...)`` and re-derives the UTC offset
    on every arithmetic result, so wall-clock times survive DST transitions.
    """
    return ZoneInfo(get_main_config().timezone)


def _calendar_dedup_key(event: object) -> tuple[object, ...]:
    """Build a stable dedup key for a calendar event's armed timer.

    When the event has a ``uid`` we trust ``(uid, start)``. UID-less events
    (common for expanded ICS recurrences) previously fell back to just
    ``(summary, start)``, which collapsed two distinct same-title/same-time
    events into one armed timer — silently dropping fires. Include ``end`` and
    ``location`` as extra discriminators to make collisions far less likely.
    """
    uid = getattr(event, "uid", None)
    if uid:
        return ("uid", uid, getattr(event, "start", None))
    return (
        "fallback",
        getattr(event, "summary", None),
        getattr(event, "start", None),
        getattr(event, "end", None),
        getattr(event, "location", None),
    )


def _now_in_config_tz() -> datetime.datetime:
    return datetime.datetime.now(tz=_get_config_zoneinfo())


class CallbacksPlugin(AppPlugin):
    _wrapper: AppWrapper
    __hass: hass.HassPlugin | None
    __register: CallbackRegister

    def __init__(
        self,
        name: str,
        wrapper: AppWrapper,
        register: CallbackRegister,
    ) -> None:
        super().__init__(name, wrapper)
        self.__register = register

    def prepare(self) -> None:
        from domovoy.plugins import http as _http_plugin  # noqa: PLC0415

        self.__hass = self._wrapper.get_plugin(hass.HassPlugin)
        self.__http = self._wrapper.get_plugin(_http_plugin.HttpPlugin)

    def _now(self) -> datetime.datetime:
        """Single clock seam for timer/duration math in the config timezone.

        Every ``TimerHandle`` reads the current time through this method rather
        than calling ``datetime.now`` directly, so a test harness with a fake
        clock can patch scheduling deterministically in one place.
        """
        return _now_in_config_tz()

    def listen_event(
        self,
        events: str | list[str],
        callback: EventListenerCallback,
        *,
        oneshot: bool = False,
    ) -> str:
        signature = inspect.signature(callback)

        # Detect VAR_KEYWORD / VAR_POSITIONAL so **kwargs callbacks
        # receive all available data instead of an empty dict.
        params = signature.parameters
        has_var_keyword = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        valid_params = set(params.keys())

        async def wrapper(event_name: str, data: dict[str, Any]) -> None:
            if has_var_keyword:
                call_args: dict[str, Any] = {"event_name": event_name, "data": data}
            else:
                call_args = {}
                if "event_name" in valid_params:
                    call_args["event_name"] = event_name
                if "data" in valid_params:
                    call_args["data"] = data

            result = callback(**call_args)

            if inspect.isawaitable(result):
                await result

        set_callback_true_information(wrapper, callback)
        return self.listen_event_extended(events, wrapper, oneshot)

    def listen_app_event(
        self,
        event: str,
        callback: EventListenerCallback,
        *,
        oneshot: bool = False,
    ) -> str:
        """Listen to a local-bus event emitted by ``self.apps.emit()``.

        Local events travel **only** within the engine — they never reach Home
        Assistant and are completely invisible to :meth:`listen_event` listeners.
        This makes :meth:`listen_app_event` safe to use in HA-optional / standalone
        mode and appropriate for high-frequency inter-app signals that should not
        pollute the HA event log.

        Callback signature follows the same flexible convention as
        :meth:`listen_event`: include only the keyword parameters you need from
        ``event_name`` and ``data``.

        The callback is registered through the normal callback-register machinery
        so it inherits full instrumentation: invocation counting, timing,
        per-callback history, and automatic cancellation on app termination or
        hot reload.

        Args:
            event: The application-defined event name to subscribe to (same
                string passed to ``self.apps.emit(event, ...)``).  Must not
                start with ``"domovoy.local:"`` — that prefix is an
                implementation detail added internally.
            callback: Sync or async callable.  Receives zero or more of
                ``event_name`` and ``data`` as keyword arguments.
            oneshot: If ``True``, the listener is cancelled after the first
                delivery.

        Returns:
            The callback id, usable with :meth:`cancel_callback`.

        Example::

            # Publisher:
            await self.apps.emit("occupancy_changed", {"room": "kitchen", "occupied": True})

            # Consumer (in initialize()):
            self.callbacks.listen_app_event("occupancy_changed", self.on_occupancy)

            async def on_occupancy(self, *, data: dict) -> None:
                room = data.get("room")
                occupied = data.get("occupied")
                ...

        """
        from domovoy.plugins.apps import _LOCAL_EVENT_PREFIX, _local_event_name  # noqa: PLC0415

        if event.startswith(_LOCAL_EVENT_PREFIX):
            msg = (
                f"Event name {event!r} must not start with the reserved prefix"
                f" {_LOCAL_EVENT_PREFIX!r}; the prefix is added internally."
            )
            raise ValueError(msg)

        return self.listen_event(
            _local_event_name(event),
            callback,
            oneshot=oneshot,
        )

    def listen_event_extended(
        self,
        events: str | list[str],
        callback: Callable[Concatenate[str, dict[str, Any], P], None | Awaitable[None]],
        oneshot: bool = False,  # noqa: FBT001, FBT002
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str:
        context_logger.set(self._wrapper.logger)

        instrumented_callback = self._wrapper.instrument_app_callback(callback)

        # Track whether a oneshot has already been consumed so that a
        # second event arriving before the first cancel completes (under bursts)
        # does not fire the callback a second time.
        _oneshot_consumed: bool = False

        @self._wrapper.handle_exception_and_logging(callback)
        async def listen_event_callback(
            callback_id: str,
            event: str,
            event_data: dict[str, Any],
        ) -> None:
            nonlocal _oneshot_consumed

            # Use get_callback_class helper so plain functions log their
            # class name rather than the class object itself (e.g. "function"
            # instead of "<class 'function'>").
            self._wrapper.logger.trace(
                "Calling Listen Event Callback: {cls_name}.{func_name} from callback_id: {callback_id}",
                cls_name=get_callback_class(callback),
                func_name=get_callback_true_name(callback),
                callback_id=callback_id,
            )

            if oneshot:
                # Guard against burst re-delivery; record stats
                # BEFORE cancelling so times_called is incremented while the
                # registration still exists in the dict.
                if _oneshot_consumed:
                    return
                _oneshot_consumed = True

            await instrumented_callback(
                callback_id,
                event,
                event_data,
                *callback_args,
                **callback_kwargs,
            )

            if oneshot:
                # Cancel after instrumented_callback so the registration is still
                # present when __callback_called increments times_called.
                self.cancel_callback(callback_id)

        return self.__register.add_event_callback(
            self._wrapper,
            listen_event_callback,
            events,
        )

    def listen_typed_event(
        self,
        event_type: type[TypedHassEvent],
        callback: Callable[[TypedHassEvent], None | Awaitable[None]],
        *,
        events: str | list[str] | None = None,
        oneshot: bool = False,
    ) -> str:
        """Listen to a well-known Home Assistant event with a typed payload.

        Thin sugar over :meth:`listen_event`: the raw event data dict is parsed
        into ``event_type`` before the callback is invoked, so the callback
        receives a frozen dataclass instead of ``dict[str, Any]``. If parsing
        fails (malformed or unexpected payload), a warning is logged and the
        event is dropped — the app never crashes.

        Args:
            event_type: A :class:`~domovoy.plugins.hass.events.HassEvent`
                subclass (e.g. ``AutomationTriggered``, ``ZhaEvent``).
            callback: Sync or async callable receiving the parsed event
                instance as its single argument.
            events: Optional override for the HA bus event name(s) to
                subscribe to. Defaults to ``event_type.event_name``.
            oneshot: If True, the callback fires once and is auto-cancelled.

        Returns:
            The callback id, usable with :meth:`cancel_callback`.

        Example:
            from domovoy.plugins.hass.events import AutomationTriggered

            self.callbacks.listen_typed_event(AutomationTriggered, self.on_automation)

            async def on_automation(self, ev: AutomationTriggered) -> None:
                self.log.info("{name} fired", name=ev.name)

        """
        context_logger.set(self._wrapper.logger)

        if events is None:
            events = event_type.event_name

        async def typed_event_wrapper(event_name: str, data: dict[str, Any]) -> None:
            typed_event = parse_event_or_none(event_type, data)
            if typed_event is None:
                self._wrapper.logger.warning(
                    "Dropping event {event_name!r}: payload could not be parsed as {event_type}. Payload: {data!r}",
                    event_name=event_name,
                    event_type=event_type.__name__,
                    data=data,
                )
                return

            result = callback(typed_event)
            if inspect.isawaitable(result):
                await result

        set_callback_true_information(typed_event_wrapper, callback)
        return self.listen_event_extended(events, typed_event_wrapper, oneshot)

    def listen_webhook(
        self,
        webhook_path: str,
        callback: WebhookCallback,
        body_type: AnyWebhookBodyType | None = None,
        *,
        auth: WebhookAuthPolicy | None = None,
        methods: list[str] | None = None,
        max_body_bytes: int | None = None,
        rate_limit: RateLimit | None = None,
    ) -> str:
        """Register an HTTP webhook endpoint for this app.

        Args:
            webhook_path: Path suffix under ``/apps/{app_name}/``.
            callback: Sync or async callable; receives any subset of
                ``body``, ``data``, ``headers``, ``query``, ``path``.
            body_type: Optional body-type class controlling how the request
                body is parsed.  Defaults to bare
                :class:`~domovoy.plugins.callbacks.webhook_data.WebhookBody`
                (JSON).  See body types below.
            auth: Optional per-webhook authentication policy.
                Pass a :class:`~domovoy.plugins.callbacks.webhook_auth.BearerToken`,
                :class:`~domovoy.plugins.callbacks.webhook_auth.QueryToken`, or
                :class:`~domovoy.plugins.callbacks.webhook_auth.HmacSha256` instance.
                When set, the policy is checked *before* body deserialization,
                and a failing check returns 401/403 without invoking the
                callback.  When ``None`` (default), the global webhook bearer
                gate (``webapi.webhooks.auth_required``) applies instead.
            methods: List of HTTP methods this webhook accepts.
                Defaults to ``["POST"]``.  Pass ``["GET", "POST"]`` to accept
                both GET and POST.  GET requests skip body parsing and deliver
                query parameters via :attr:`WebhookData.query`.  Supported
                values: ``"GET"``, ``"POST"``, ``"PUT"``, ``"PATCH"``,
                ``"DELETE"``, ``"HEAD"``.
            max_body_bytes: Optional maximum request body size in bytes.
                When set, requests whose raw body exceeds this
                limit are rejected with 413 before auth runs.
            rate_limit: Optional per-path sliding-window rate limiter.
                When set, requests that exceed the configured
                rate after passing auth are rejected with 429.  State resets on
                app reload.

        Returns:
            The callback id, usable with :meth:`cancel_callback`.

        Example::

            from domovoy.plugins.callbacks.webhook_auth import HmacSha256, BearerToken
            from domovoy.plugins.callbacks.webhook_data import (
                FormBody, PlainTextBody, EmptyBody
            )

            # GitHub-style HMAC verification (JSON body, default POST)
            self.callbacks.listen_webhook(
                "github",
                self._on_push,
                body_type=PushPayload,
                auth=HmacSha256(secret=SecretRef("github_webhook_secret")),
            )

            # Twilio / form-encoded body
            self.callbacks.listen_webhook(
                "sms",
                self._on_sms,
                body_type=SmsPayload,  # SmsPayload(FormBody)
            )

            # Plain text body
            self.callbacks.listen_webhook(
                "note",
                self._on_note,
                body_type=PlainTextBody,
            )

            # GET-only webhook (IP camera, Tasmota rule, etc.)
            self.callbacks.listen_webhook(
                "cam/motion",
                self._on_motion,
                body_type=EmptyBody,
                methods=["GET", "POST"],
            )

            # Simple bearer token
            self.callbacks.listen_webhook(
                "doorbell",
                self._on_ring,
                auth=BearerToken(SecretRef("doorbell_token")),
            )

        """
        context_logger.set(self._wrapper.logger)

        signature = inspect.signature(callback)
        valid_params = set(signature.parameters.keys())

        return_annotation = signature.return_annotation
        returns_response = (
            return_annotation is not inspect.Parameter.empty
            and return_annotation is not None
            and return_annotation != "None"
        )
        # The response-mode flag is inferred from the return annotation;
        # warn so developers know the annotation is load-bearing and that
        # from-__future__-annotations string forms may silently disable response
        # mode (e.g. "Optional[None]" evaluates truthy and enables response mode
        # unexpectedly, while an unannotated callback silently discards returns).
        if returns_response:
            self._wrapper.logger.debug(
                "Webhook callback {callback_name!r} has a non-None return annotation"
                " ({annotation!r}); response mode is ENABLED — the HTTP response"
                " will be built from the callback's return value. Omit the annotation"
                " or annotate '-> None' to use fire-and-forget (204) mode instead.",
                callback_name=get_callback_true_name(callback),
                annotation=return_annotation,
            )

        async def adapted_callback(body: WebhookBody, data: WebhookData) -> WebhookResponseValue | None:
            call_args: dict[str, Any] = {}
            if "body" in valid_params:
                call_args["body"] = body
            if "data" in valid_params:
                call_args["data"] = data
            if "headers" in valid_params:
                call_args["headers"] = data.headers
            if "query" in valid_params:
                call_args["query"] = data.query
            if "path" in valid_params:
                call_args["path"] = data.path

            result = callback(**call_args)

            if inspect.isawaitable(result):
                return await result
            return result

        set_callback_true_information(adapted_callback, callback)

        return self.__register.add_webhook_callback(
            self._wrapper,
            adapted_callback,
            webhook_path,
            body_type,
            returns_response=returns_response,
            auth_policy=auth,
            methods=methods,
            max_body_bytes=max_body_bytes,
            rate_limit=rate_limit,
        )

    def listen_state(
        self,
        entity_id: EntityID | Sequence[EntityID],
        callback: EntityListenerCallback,
        *,
        immediate: bool = False,
        oneshot: bool = False,
        to: FilterSpec = None,
        from_: FilterSpec = None,
        for_: Interval | datetime.timedelta | str | None = None,
        debounce: Interval | datetime.timedelta | str | None = None,
        throttle: Interval | datetime.timedelta | str | None = None,
        cooldown: Interval | datetime.timedelta | str | None = None,
        when: WhenSpec = None,
    ) -> list[str]:
        """Listen to entity state changes, optionally filtered.

        ``to`` / ``from_`` accept a scalar or a tuple/list and compare against the
        parsed state value delivered to the callback (a state transition only
        fires when the new state is in ``to`` and the old state is in ``from_``).
        ``for_`` (an ``Interval`` / ``timedelta`` / parseable string like ``"5m"``)
        implements HA-style stable-state semantics: the callback fires only once
        the matching value has held for the whole duration, and any change away
        before then cancels the pending fire.

        Rate controls — mutually exclusive with each other:

        - ``debounce``: trailing-edge. A matching transition arms (or re-arms) a
          timer; the callback fires once after the burst settles, with the LAST
          event's values. Any new matching transition before the timer expires
          resets the countdown.
        - ``throttle``: leading-edge. The first matching transition fires
          immediately; subsequent transitions are suppressed until the window
          elapses. One fire per window.
        - ``cooldown``: alias for ``throttle`` semantics (leading-edge + silence
          window). Provided as a distinct name for readability when the intent is
          "enforce a minimum gap between firings" rather than "rate-limit a burst".

        Condition guard:

        - ``when``: A single condition, list of conditions, or ``None``. The guard
          is evaluated *after* all other pipeline stages (filter, for_, rate
          controls). If the guard returns ``False``, the callback is suppressed and
          a ``SKIPPED_FILTERED`` history entry is recorded. A list of conditions is
          treated as implicit ``AllOf``. Accepts any callable returning ``bool``,
          or built-in helpers: ``StateIs``, ``NumericState``, ``TimeBetween``,
          ``SunIs``, ``AnyOf``, ``AllOf``, ``Not``, ``Predicate`` from
          ``domovoy.plugins.callbacks.conditions``.
        """
        return self.listen_attribute(
            entity_id,
            "state",
            callback,
            immediate=immediate,
            oneshot=oneshot,
            to=to,
            from_=from_,
            for_=for_,
            debounce=debounce,
            throttle=throttle,
            cooldown=cooldown,
            when=when,
        )

    def listen_attribute(
        self,
        entity_id: EntityID | Sequence[EntityID],
        attribute: str,
        callback: EntityListenerCallback,
        *,
        immediate: bool = False,
        oneshot: bool = False,
        to: FilterSpec = None,
        from_: FilterSpec = None,
        for_: Interval | datetime.timedelta | str | None = None,
        debounce: Interval | datetime.timedelta | str | None = None,
        throttle: Interval | datetime.timedelta | str | None = None,
        cooldown: Interval | datetime.timedelta | str | None = None,
        when: WhenSpec = None,
    ) -> list[str]:
        signature = inspect.signature(callback)

        # A callback declared as ``def cb(**kwargs)`` has
        # ``signature.parameters`` == {"kwargs": <VAR_KEYWORD>}; passing only
        # names in valid_params would never match "entity_id" etc.  Detect
        # VAR_KEYWORD / VAR_POSITIONAL parameters so their presence means "accept
        # anything" rather than "accept nothing".
        params = signature.parameters
        has_var_keyword = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        has_var_positional = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values())
        valid_params = set(params.keys())

        async def wrapper(entity_id: EntityID, attribute: str, old: HassValue, new: HassValue) -> None:
            if has_var_keyword:
                # Pass all available named arguments into **kwargs.
                call_args: dict[str, Any] = {
                    "entity_id": entity_id,
                    "attribute": attribute,
                    "old": old,
                    "new": new,
                }
            elif has_var_positional:
                # Cannot map named params to positional; call with no args so
                # *args receives an empty tuple (preserves existing behaviour for
                # *args; callers should use named params for clarity).
                call_args = {}
            else:
                call_args = {}
                if "entity_id" in valid_params:
                    call_args["entity_id"] = entity_id
                if "attribute" in valid_params:
                    call_args["attribute"] = attribute
                if "old" in valid_params:
                    call_args["old"] = old
                if "new" in valid_params:
                    call_args["new"] = new

            result = callback(**call_args)

            if inspect.isawaitable(result):
                await result

        set_callback_true_information(wrapper, callback)
        # The filter, rate-control, and condition-guard kwargs
        # are framework-reserved, not callback arguments, so they are handed to
        # the extended variant through a plain dict (which it pops before
        # forwarding the rest to the callback) rather than as typed ParamSpec kwargs.
        filter_kwargs: dict[str, Any] = {
            "to": to,
            "from_": from_,
            "for_": for_,
            "debounce": debounce,
            "throttle": throttle,
            "cooldown": cooldown,
            "when": when,
        }
        return self.listen_attribute_extended(
            entity_id,
            attribute,
            wrapper,
            immediate,
            oneshot,
            **filter_kwargs,
        )

    def listen_state_extended(
        self,
        entity_id: EntityID | list[EntityID],
        callback: Callable[
            Concatenate[EntityID, str, HassValue, HassValue, P],
            None | Awaitable[None],
        ],
        immediate: bool = False,  # noqa: FBT001, FBT002
        oneshot: bool = False,  # noqa: FBT001, FBT002
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> list[str]:
        return self.listen_attribute_extended(
            entity_id,
            "state",
            callback,
            immediate,
            oneshot,
            *callback_args,
            **callback_kwargs,
        )

    def listen_attribute_extended(
        self,
        entity_id: EntityID | Sequence[EntityID],
        attribute: str,
        callback: Callable[
            Concatenate[EntityID, str, HassValue, HassValue, P],
            None | Awaitable[None],
        ],
        immediate: bool = False,  # noqa: FBT001, FBT002
        oneshot: bool = False,  # noqa: FBT001, FBT002
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> list[str]:
        # ``to`` / ``from_`` / ``for_`` / ``debounce`` /
        # ``throttle`` / ``cooldown`` / ``when`` are reserved listener kwargs.
        # Because the extended variants forward arbitrary ``**kwargs`` to the
        # callback via ParamSpec — which forbids keyword-only params between
        # ``*P.args`` and ``**P.kwargs`` — they are extracted from
        # ``callback_kwargs`` here rather than declared in the signature. The
        # non-extended ``listen_state`` / ``listen_attribute`` expose them as
        # proper keyword-only params and forward them through this same channel.
        to: FilterSpec = callback_kwargs.pop("to", None)  # type: ignore[assignment]
        from_: FilterSpec = callback_kwargs.pop("from_", None)  # type: ignore[assignment]
        for_: Interval | datetime.timedelta | str | None = callback_kwargs.pop("for_", None)  # type: ignore[assignment]
        debounce: Interval | datetime.timedelta | str | None = callback_kwargs.pop("debounce", None)  # type: ignore[assignment]
        throttle: Interval | datetime.timedelta | str | None = callback_kwargs.pop("throttle", None)  # type: ignore[assignment]
        cooldown: Interval | datetime.timedelta | str | None = callback_kwargs.pop("cooldown", None)  # type: ignore[assignment]
        # Condition guard — normalised once at registration.
        _raw_when: WhenSpec = callback_kwargs.pop("when", None)  # type: ignore[assignment]
        when_guard: Condition | None = _normalize_when(_raw_when)

        context_logger.set(self._wrapper.logger)
        target_entity_id = entity_id
        if not isinstance(target_entity_id, Sequence):
            target_entity_id = [target_entity_id]

        for eid in target_entity_id:
            if isinstance(eid, str):
                raise TypeError("Passed entity_id as str and not as EntityID")

        if self.__hass is not None:
            self.__hass.warn_if_entity_doesnt_exists(target_entity_id)

        target_entity_id = set(target_entity_id)

        instrumented_callback = self._wrapper.instrument_app_callback(callback)

        # Build the (pure) to=/from_= filter stage and coerce the
        # for_= stable-state duration once. Both are optional; when neither is
        # present the listener runs on exactly its unfiltered code path.
        listener_filter = ListenerFilter.build(to=to, from_=from_)
        for_interval: Interval | None = None
        if for_ is not None:
            for_interval = to_interval(for_)
            if not for_interval.is_valid():
                raise DomovoySchedulerError(
                    "Cannot use a for_ duration that is empty or negative",
                )

        # Validate the mutually exclusive rate controls and coerce
        # the window once. ``debounce`` is trailing-edge (fire once with the LAST
        # event after the burst settles), ``throttle`` is leading-edge (fire
        # immediately, then suppress until the window elapses), and ``cooldown``
        # is an alias for ``throttle`` semantics — a separate name for intent
        # readability ("enforce a minimum gap") with identical behavior. Rate
        # controls compose freely with to=/from_=/for_ (they see only transitions
        # that already passed filtering and any stable-state hold) but are
        # mutually exclusive with each other.
        supplied_rate = {
            name: value
            for name, value in (("debounce", debounce), ("throttle", throttle), ("cooldown", cooldown))
            if value is not None
        }
        if len(supplied_rate) > 1:
            msg = f"debounce=, throttle=, and cooldown= are mutually exclusive; got {sorted(supplied_rate)}"
            raise DomovoySchedulerError(msg)
        rate_mode: str | None = next(iter(supplied_rate), None)
        rate_interval: Interval | None = None
        if rate_mode is not None:
            rate_interval = to_interval(supplied_rate[rate_mode])
            if not rate_interval.is_valid():
                msg = f"Cannot use a {rate_mode} window that is empty or negative"
                raise DomovoySchedulerError(msg)

        # One pending stable-state timer per entity (multi-entity
        # listeners share this closure, so timers must be keyed by entity). Each
        # TimerHandle is owned by the app wrapper (via its scheduler
        # registration) and therefore auto-cancelled on app termination/reload.
        pending_for_timers: dict[EntityID, TimerHandle[Any]] = {}

        # Rate-control state, shared by all sibling entity
        # registrations of this listener (one timer/window
        # per callback registration, not per entity — the thing being
        # rate-limited is the *reaction*, i.e. the callback itself).
        #
        # - ``debounce_timer`` / ``debounce_payload``: the pending trailing-edge
        #   fire and the LAST matched transition it will deliver. The TimerHandle
        #   is owned by the app wrapper (via its scheduler registration) and is
        #   auto-cancelled on app termination/reload, so no debounce fire can
        #   leak across a reload.
        # - ``rate_window_until``: for throttle/cooldown, the instant (read via
        #   the ``_now`` clock seam, never a direct wall-clock call) before which
        #   matched transitions are suppressed.
        debounce_timer: TimerHandle[[]] | None = None
        debounce_payload: tuple[str, EntityID, HassValue, HassValue] | None = None
        rate_window_until: datetime.datetime | None = None

        # Capture the full list of all registered ids so that a
        # oneshot can cancel ALL sibling registrations, not just the one that
        # happened to fire first.  ``all_callback_ids`` is populated after the
        # list-comprehension below and is safe to close over because the closure
        # is only ever called after registration is complete.
        all_callback_ids: list[str] = []

        # Prevent a oneshot from firing more than once when
        # multiple entities change simultaneously or a burst delivers two events
        # before the first cancel completes.
        _oneshot_consumed: bool = False

        def _update_description() -> None:
            # Surface filters, pending stable-state timers,
            # rate-control settings, and condition guards on the callback
            # registration so GraphQL/MCP show "why/when" without reading the
            # app source. Applied to every sibling registration.
            parts: list[str] = []
            if listener_filter is not None:
                parts.append(listener_filter.describe())
            if for_interval is not None:
                pending = len(pending_for_timers)
                suffix = f" ({pending} pending)" if pending else ""
                parts.append(f"for_={for_interval.total_seconds():g}s{suffix}")
            if rate_mode is not None and rate_interval is not None:
                rate_part = f"{rate_mode}={rate_interval.total_seconds():g}s"
                if rate_mode == "debounce":
                    if debounce_timer is not None and debounce_timer.is_active:
                        rate_part += " (pending)"
                elif rate_window_until is not None and self._now() < rate_window_until:
                    rate_part += f" (window until {rate_window_until:%H:%M:%S})"
                parts.append(rate_part)
            if when_guard is not None:
                parts.append(f"when={when_guard!r}")
            desc = ", ".join(p for p in parts if p) or None
            for cid in all_callback_ids:
                registration = self._wrapper.event_callbacks.get(cid)
                if registration is not None:
                    registration.description = desc

        async def _invoke_matched(
            callback_id: str,
            event_entity_id: EntityID,
            old_value: HassValue,
            new_value: HassValue,
        ) -> None:
            nonlocal _oneshot_consumed
            if oneshot:
                # Guard against burst re-delivery; mark consumed
                # BEFORE awaiting so a concurrent event also hits the guard.
                if _oneshot_consumed:
                    return
                _oneshot_consumed = True

            # Condition guard — evaluated last in the pipeline so
            # it runs after to=/from_= filters, for_= stability, and rate
            # controls.  A guard failure records SKIPPED_FILTERED and returns
            # without invoking the callback or incrementing times_called.
            if when_guard is not None:
                guard_passed = await evaluate_when(when_guard, hass=self.__hass)
                if not guard_passed:
                    self._wrapper.record_skipped_filtered(
                        callback_id,
                        reason=f"when= guard {when_guard!r} returned False",
                        args=callback_args,
                        kwargs=dict(callback_kwargs),
                    )
                    # Undo the oneshot-consumed flag: the guard prevented the
                    # callback from running, so the oneshot is NOT consumed.
                    if oneshot:
                        _oneshot_consumed = False
                    return

            # Run instrumented_callback BEFORE cancelling so that
            # times_called / last_call_datetime are recorded while the
            # registration still exists in the dict.
            await instrumented_callback(
                callback_id,
                event_entity_id,
                attribute,
                old_value,
                new_value,
                *callback_args,
                **callback_kwargs,
            )

            if oneshot:
                # Cancel ALL sibling registrations so no other entity in
                # the multi-entity subscription can fire the callback again.
                for cid in all_callback_ids:
                    self.cancel_callback(cid)

        async def _fire_debounced() -> None:
            # The debounce timer expired — the burst has settled.
            # Deliver the LAST transition observed during the burst through the
            # normal matched path (increments stats). Clear the pending state
            # first so a fire cannot leave a stale handle/payload behind.
            nonlocal debounce_timer, debounce_payload
            payload = debounce_payload
            debounce_timer = None
            debounce_payload = None
            _update_description()
            if payload is None:
                return
            await _invoke_matched(*payload)

        async def _rate_gate(
            callback_id: str,
            event_entity_id: EntityID,
            old_value: HassValue,
            new_value: HassValue,
        ) -> None:
            """Rate-control stage.

            Slots between the listener filter/for_ stages and
            ``_invoke_matched`` — it only ever sees transitions that already
            passed ``to=``/``from_=`` matching and any ``for_`` stable-state
            hold, and it reuses ``_invoke_matched`` unchanged as the invocation
            tail.

            - No rate control configured: pass straight through (existing
              listeners keep exactly their previous code path).
            - ``debounce`` (trailing edge): remember this transition as the
              latest burst payload and (re)arm the settle timer. Each transition
              that supersedes a pending one leaves a SKIPPED_FILTERED breadcrumb
              for the superseded payload; the callback fires once, after
              ``debounce`` of quiet, with the LAST event's values.
            - ``throttle`` / ``cooldown`` (leading edge): if no suppression
              window is open, invoke immediately and open a window of the
              configured length (measured via the ``_now`` clock seam);
              transitions inside the window are suppressed with a
              SKIPPED_FILTERED breadcrumb and do NOT extend the window, so the
              next transition after it elapses fires immediately.
            """
            nonlocal debounce_timer, debounce_payload, rate_window_until

            if rate_mode is None or rate_interval is None:
                await _invoke_matched(callback_id, event_entity_id, old_value, new_value)
                return

            if rate_mode == "debounce":
                superseded = debounce_payload
                debounce_payload = (callback_id, event_entity_id, old_value, new_value)
                if debounce_timer is not None and debounce_timer.is_active:
                    # Burst still going: restart the settle countdown and record
                    # why the previously-held transition will never fire.
                    debounce_timer.restart()
                    if superseded is not None:
                        self._wrapper.record_skipped_filtered(
                            callback_id,
                            reason=(
                                f"debounce ({rate_interval.total_seconds():g}s) coalesced transition"
                                f" {superseded[2]!r} -> {superseded[3]!r}; superseded by newer transition"
                                f" to {new_value!r}"
                            ),
                            args=callback_args,
                            kwargs=callback_kwargs,
                        )
                else:
                    debounce_timer = self.timer(rate_interval, _fire_debounced)
                _update_description()
                return

            # throttle / cooldown: leading edge + suppression window.
            now = self._now()
            if rate_window_until is None or now >= rate_window_until:
                rate_window_until = now + rate_interval.to_timedelta()
                _update_description()
                await _invoke_matched(callback_id, event_entity_id, old_value, new_value)
                return

            remaining = (rate_window_until - now).total_seconds()
            self._wrapper.record_skipped_filtered(
                callback_id,
                reason=(
                    f"{rate_mode} ({rate_interval.total_seconds():g}s) suppressed transition"
                    f" {old_value!r} -> {new_value!r}; window open for another {remaining:g}s"
                ),
                args=callback_args,
                kwargs=callback_kwargs,
            )

        @self._wrapper.handle_exception_and_logging(callback)
        async def listen_attribute_callback(
            callback_id: str,
            _event_name: str,
            event_data: dict[str, Any],
        ) -> None:
            context_logger.set(self._wrapper.logger)
            event_entity_id = get_type_instance_for_entity_id(event_data["entity_id"])

            if event_entity_id not in target_entity_id:
                # Log and return — do NOT fall through to invoke the
                # callback with foreign entity data.
                self._wrapper.logger.warning(
                    "Received callback for entity_id that should not be part of"
                    " callback. '{event_entity_id}' not in '{target_entity_id}'",
                    event_entity_id=event_entity_id,
                    target_entity_id=target_entity_id,
                )
                return

            new_state = event_data.get("new_state", {}) or {}
            old_state = event_data.get("old_state", {}) or {}

            if attribute == "all":
                old_value = old_state
                new_value = new_state

            elif attribute == "state":
                old_value = old_state.get("state", None)
                new_value = new_state.get("state", None)

                if old_value == new_value:
                    return

            else:
                old_value = old_state.get("attributes", {}).get(attribute, None)
                new_value = new_state.get("attributes", {}).get(attribute, None)

                if old_value == new_value:
                    return

            callback_cls_name = get_callback_class(callback)

            self._wrapper.logger.trace(
                "Calling Entity Callback: {cls_name}.{func_name}",
                cls_name=callback_cls_name,
                func_name=get_callback_true_name(callback),
            )

            # -- listener filter pipeline ---------------------------------------
            # Stage 1: to=/from_= matcher. Rejected transitions never invoke the
            # callback, do not increment times_called, but leave a
            # SKIPPED_FILTERED breadcrumb. Stage 3 (_rate_gate)
            # slots in AFTER a transition passes this stage (and any for_ hold),
            # reusing _invoke_matched unchanged.
            matched = listener_filter is None or listener_filter.matches(old_value, new_value)

            if not matched:
                # If a for_ timer was armed for this entity, the value has now
                # changed away before it could expire: cancel the pending fire.
                pending = pending_for_timers.pop(event_entity_id, None)
                if pending is not None:
                    pending.cancel()
                    _update_description()
                if listener_filter is not None:
                    self._wrapper.record_skipped_filtered(
                        callback_id,
                        reason=(
                            f"transition {old_value!r} -> {new_value!r} rejected by"
                            f" filter ({listener_filter.describe()})"
                        ),
                        args=callback_args,
                        kwargs=callback_kwargs,
                    )
                return

            # Stage 2: for_= stable-state hold. Arm (or re-arm on flap) a timer;
            # the callback only fires if the matching value survives the whole
            # duration. Without for_, a matched transition proceeds straight to
            # the rate-control stage, which is a no-op passthrough
            # to _invoke_matched when no rate control is configured.
            if for_interval is None:
                await _rate_gate(callback_id, event_entity_id, old_value, new_value)
                return

            existing = pending_for_timers.pop(event_entity_id, None)
            if existing is not None:
                # Flapping within the matching set: the previous armed fire is
                # superseded before it could fire. Cancel it and record why.
                existing.cancel()
                self._wrapper.record_skipped_filtered(
                    callback_id,
                    reason=(
                        f"for_ stable-state timer reset by new matching transition"
                        f" to {new_value!r} before {for_interval.total_seconds():g}s elapsed"
                    ),
                    args=callback_args,
                    kwargs=callback_kwargs,
                )

            async def _fire_stable(
                fired_entity: EntityID = event_entity_id,
                fired_old: HassValue = old_value,
                fired_new: HassValue = new_value,
                fired_cb_id: str = callback_id,
            ) -> None:
                # The timer fired: the value held for the full duration. Drop the
                # pending handle first so a fire cannot leave a stale entry, then
                # hand off to the rate-control stage (a passthrough to
                # _invoke_matched when no rate control is configured).
                pending_for_timers.pop(fired_entity, None)
                _update_description()
                await _rate_gate(fired_cb_id, fired_entity, fired_old, fired_new)

            pending_for_timers[event_entity_id] = self.timer(for_interval, _fire_stable)
            _update_description()

        all_callback_ids[:] = [
            self.__register.add_event_callback(
                self._wrapper,
                listen_attribute_callback,
                f"state_changed={eid}",
            )
            for eid in target_entity_id
        ]

        # Publish the initial filter/duration description now that
        # the sibling registrations exist.
        _update_description()

        if immediate:

            @self._wrapper.handle_exception_and_logging(callback)
            async def immediate_callback(scheduler_callback_id: str) -> None:
                all_eid = wrap_entity_id_as_list(entity_id)
                all_immediate_calls: list[Awaitable[None]] = []
                for eid in all_eid:
                    eid_state = self.__hass.get_full_state(eid) if self.__hass is not None else None
                    if eid_state is not None:
                        # Use the first real callback id (or the scheduler id as
                        # fallback) so stats track against an actual registration.
                        # The ephemeral prefix makes cancel_callback a no-op for
                        # the synthetic id, which is the desired behaviour here
                        # (we cancel the scheduler job below, not the listener).
                        effective_id = (
                            all_callback_ids[0] if all_callback_ids else f"ephemeral_callback-{scheduler_callback_id}"
                        )
                        all_immediate_calls.append(
                            listen_attribute_callback(
                                effective_id,
                                "immediate_state_notification",
                                {
                                    "entity_id": eid,
                                    "new_state": eid_state.to_dict(),
                                },
                            ),
                        )

                # Cancel the one-shot scheduler job that triggered this callback;
                # the real entity listeners remain active unless oneshot consumed
                # them above.
                self.cancel_callback(scheduler_callback_id)

                await asyncio.gather(*all_immediate_calls)

            current_date = get_datetime_now_with_config_timezone()

            self.__register.add_scheduler_callback(
                self._wrapper,
                immediate_callback,
                None,
                current_date,
            )

        return all_callback_ids or []

    def cancel_callback(self, callback_id: str) -> None:
        context_logger.set(self._wrapper.logger)
        self.__register.cancel_callback(self._wrapper, callback_id)

    def run_once(
        self,
        time: datetime.time,
        callback: Callable[P, None | Awaitable[None]],
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str:
        # Pop the reserved ``when=`` kwarg before forwarding to run_at.
        # Declaring ``when`` after ``*P.args`` is a ParamSpec constraint violation;
        # callers pass it as a kwarg that we intercept here.
        _raw_when: WhenSpec = callback_kwargs.pop("when", None)  # type: ignore[assignment]
        _when_guard = _normalize_when(_raw_when)

        context_logger.set(self._wrapper.logger)
        tz = _get_config_zoneinfo()
        current_date = datetime.datetime.now(tz=tz)

        # Build the target wall-clock time from the calendar date (not by
        # replacing fields on ``now``): ``ZoneInfo`` re-derives the UTC offset,
        # and dropping microseconds avoids the boundary case where a target
        # equal to "now" to the second was treated as in the future by run_at.
        target_date = datetime.datetime.combine(
            current_date.date(),
            time,
            tzinfo=tz,
        )

        if target_date < current_date:
            target_date = datetime.datetime.combine(
                current_date.date() + datetime.timedelta(days=1),
                time,
                tzinfo=tz,
            )

        return self._run_at_impl(callback, target_date, *callback_args, _when_guard=_when_guard, **callback_kwargs)

    def run_in(
        self,
        interval: Interval | datetime.timedelta | str,
        callback: Callable[P, None | Awaitable[None]],
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str:
        # Pop the reserved ``when=`` kwarg before forwarding.
        _raw_when: WhenSpec = callback_kwargs.pop("when", None)  # type: ignore[assignment]
        _when_guard = _normalize_when(_raw_when)

        # Coerce timedelta and string inputs to Interval.
        coerced_interval = to_interval(interval)

        # ``to_timedelta`` includes the milliseconds component; building the
        # delta field-by-field silently dropped it.
        dt = _now_in_config_tz() + coerced_interval.to_timedelta()

        # ``callback`` and ``datetime`` are passed positionally so any user
        # ``callback_args`` bind to run_at's *callback_args instead of colliding
        # with the ``callback`` keyword.
        return self._run_at_impl(callback, dt, *callback_args, _when_guard=_when_guard, **callback_kwargs)

    def timer(
        self,
        interval: Interval | datetime.timedelta | str,
        callback: Callable[P, None | Awaitable[None]],
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> TimerHandle[P]:
        """Create a restartable, inspectable one-shot timer.

        Returns a :class:`~domovoy.plugins.callbacks.timer_handle.TimerHandle`
        that arms a countdown of ``interval`` and invokes ``callback`` (with any
        forwarded ``*args``/``**kwargs``) when it fires. Unlike ``run_in`` — which
        returns an opaque ``str`` id and is fire-and-forget — the handle supports
        ``restart()`` / ``cancel()`` / ``extend()`` and exposes ``is_active`` /
        ``fires_at`` / ``remaining`` / ``callback_id``.

        The timer is armed immediately. Pass a handle around and call
        ``restart()`` on each triggering event to implement the classic
        motion-light "turn off N minutes after last motion" pattern without any
        manual callback-id bookkeeping.

        Existing ``run_in`` / ``run_at`` return types are unchanged; this is a
        parallel, additive API.

        Args:
            interval: Duration before the timer fires. Accepts an Interval,
                datetime.timedelta, or parseable interval string such as "5m",
                "1h30m", or "90s".
            callback: Callable to invoke when the timer fires.
            *callback_args: Positional args to forward to callback.
            **callback_kwargs: Keyword args to forward to callback.

        """
        context_logger.set(self._wrapper.logger)
        # Coerce timedelta and string inputs to Interval.
        coerced_interval = to_interval(interval)
        return TimerHandle(
            self,
            coerced_interval,
            callback,
            callback_args,
            callback_kwargs,
        )

    def _schedule_timer_fire(
        self,
        handle: TimerHandle[P],
        fires_at: datetime.datetime,
        callback: Callable[P, None | Awaitable[None]],
        callback_args: tuple[Any, ...],
        callback_kwargs: dict[str, Any],
    ) -> str:
        """Register a one-shot scheduler job on behalf of a ``TimerHandle``.

        Mirrors ``run_at``'s firing/self-cancel semantics (stats via
        ``instrument_app_callback``, exception isolation via
        ``handle_exception_and_logging``, prune the registration after firing so
        the scheduler dict does not grow unboundedly), and additionally
        notifies the owning handle so it can transition to the FIRED state.
        """
        context_logger.set(self._wrapper.logger)
        instrumented_callback = self._wrapper.instrument_app_callback(callback)

        @self._wrapper.handle_exception_and_logging(callback)
        async def scheduled_timer_callback(callback_id: str) -> None:
            self._wrapper.logger.trace(
                "Calling Timer Handle Callback: {callback_name}",
                callback_name=get_callback_name(callback),
            )

            try:
                await instrumented_callback(callback_id, *callback_args, **callback_kwargs)
            finally:
                # Notify the handle BEFORE pruning so a stale-fire guard can
                # compare against the still-current callback_id, then remove the
                # spent one-shot registration.
                handle._on_fire(callback_id)  # noqa: SLF001
                self.cancel_callback(callback_id)

        if fires_at < get_datetime_now_with_config_timezone():
            # Guard mirrors run_at: a timer must not be armed in the past.
            msg = f"Cannot schedule a timer in the past (fires_at={fires_at})."
            raise DomovoySchedulerError(msg)

        return self.__register.add_scheduler_callback(
            self._wrapper,
            scheduled_timer_callback,
            fires_at,
            fires_at,
        )

    def _cancel_timer_job(self, callback_id: str) -> None:
        """Cancel a pending timer job by callback id (no-op if already gone)."""
        if callback_id in self._wrapper.scheduler_callbacks:
            self.cancel_callback(callback_id)

    async def state_machine[TState: Enum](
        self,
        state_type: type[TState],
        *,
        initial: TState,
        transitions: dict[TState, list[TState]],
        mirror_to_servent: str | None = None,
    ) -> StateMachine[TState]:
        """Create a :class:`~domovoy.plugins.callbacks.state_machine.StateMachine`.

        Returns a validated FSM whose timers are owned by this callbacks plugin —
        they are cancelled automatically when the app terminates or reloads.

        Args:
            state_type: The ``Enum`` class whose members are the valid states.
            initial: The state the machine starts in.  No entry hooks are fired
                for the initial state (the machine is already in it).
            transitions: Mapping of ``state -> [allowed_target_states]``.  A
                state absent from the mapping is a terminal sink (cannot leave).
                An empty list is also a sink.
            mirror_to_servent: Optional servent ID string.  When supplied, a
                ``ServEntSensor`` is created via the app's ``servents`` plugin
                (requires Home Assistant) and its state is updated with the
                lower-cased state name on every successful transition.  Pass
                ``None`` to skip mirroring.

        Returns:
            A :class:`~domovoy.plugins.callbacks.state_machine.StateMachine`
            ready to use from ``initialize()``.

        Example::

            self.machine = await self.callbacks.state_machine(
                Mode,
                initial=Mode.IDLE,
                transitions={
                    Mode.IDLE: [Mode.RUNNING],
                    Mode.RUNNING: [Mode.IDLE],
                },
            )
            self.machine.on_enter(Mode.RUNNING, self._on_running)
            self.machine.after(Mode.RUNNING, Interval(minutes=5), goto=Mode.IDLE)
            await self.machine.transition_to(Mode.RUNNING)

        """
        from domovoy.plugins.callbacks.state_machine import StateMachine  # noqa: PLC0415
        from domovoy.plugins.servents import ServentsPlugin  # noqa: PLC0415

        mirror_sensor = None
        if mirror_to_servent is not None:
            servents: ServentsPlugin | None = self._wrapper.get_plugin(ServentsPlugin)
            if servents is not None:
                mirror_sensor = await servents.create_sensor(
                    mirror_to_servent,
                    mirror_to_servent.replace("_", " ").title(),
                    default_state=initial.name.lower(),
                )

        return StateMachine(
            self,
            state_type,
            initial,
            transitions,
            mirror_sensor=mirror_sensor,
        )

    def __sun_event_for_date(
        self,
        sun_event: SunEvents,
        astral_location: Location,
        delta: Interval | None,
        base_date: datetime.date,
    ) -> datetime.datetime:
        """Return the sun event (plus optional delta) for a specific date.

        ``base_date`` is the astronomical date the event is derived from; the
        returned datetime may land on a different calendar day once ``delta``
        pushes it across midnight.
        """
        sun_locations = astral_location.sun(base_date, local=True)
        sun_event_datetime = sun_locations[sun_event]
        if delta is not None:
            sun_event_datetime = sun_event_datetime + delta.to_timedelta()
        return sun_event_datetime

    def __next_future_sun_event(
        self,
        sun_event: SunEvents,
        astral_location: Location,
        delta: Interval | None,
        base_date: datetime.date,
    ) -> tuple[datetime.datetime, datetime.date]:
        """Find the first still-future sun-event occurrence from ``base_date``.

        Returns the occurrence together with the astronomical base date it was
        derived from, so the caller can advance day-by-day from the correct
        anchor: computing "tomorrow" from the fire time skips a day when a
        positive delta pushes the fire past midnight.
        """
        now = self._now().astimezone(datetime.UTC)
        candidate_date = base_date
        candidate = self.__sun_event_for_date(sun_event, astral_location, delta, candidate_date)
        # Bounded search: a delta may make several consecutive dates resolve to a
        # past instant. Cap the scan so a misconfiguration can't loop forever.
        for _ in range(367):
            if candidate >= now:
                break
            candidate_date = candidate_date + datetime.timedelta(days=1)
            candidate = self.__sun_event_for_date(sun_event, astral_location, delta, candidate_date)

        return candidate, candidate_date

    def run_daily_on_sun_event(
        self,
        callback: Callable[P, None | Awaitable[None]],
        sun_event: SunEvents,
        delta: Interval | None = None,
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str:
        # Pop the reserved ``when=`` kwarg before any use.
        # Declaring ``when`` after ``*P.args`` is a ParamSpec constraint violation;
        # callers pass it as a kwarg that we intercept here.
        _raw_when: WhenSpec = callback_kwargs.pop("when", None)  # type: ignore[assignment]
        _when_guard = _normalize_when(_raw_when)

        context_logger.set(self._wrapper.logger)

        # calculate next event
        astral_location = get_main_config().get_astral_location()

        if astral_location is None:
            raise ValueError(
                "Domovoy config is missing Astral location information.",
            )

        sun_event_datetime, base_date = self.__next_future_sun_event(
            sun_event,
            astral_location,
            delta,
            self._now().date(),
        )
        # Track the astronomical base date of the currently-scheduled occurrence
        # so the reschedule advances exactly one day from the right anchor.
        current_base_date = base_date

        self._wrapper.logger.trace(
            "Datetime for next `{sun_event}` sun event: {sun_event_datetime}. Delta: {delta}",
            sun_event=sun_event,
            sun_event_datetime=sun_event_datetime,
            delta=delta,
        )

        instrumented_callback = self._wrapper.instrument_app_callback(callback)

        @self._wrapper.handle_exception_and_logging(callback)
        async def scheduled_callback(callback_id: str) -> None:
            nonlocal current_base_date

            self._wrapper.logger.trace(
                "Calling Sun Event Callback: {callback_name}",
                callback_name=get_callback_name(callback),
            )

            # Advance from the base date of the occurrence that just fired, not
            # from the fire time's calendar date, so positive deltas that cross
            # midnight don't skip a day.
            new_sun_event_datetime, new_base_date = self.__next_future_sun_event(
                sun_event,
                astral_location,
                delta,
                current_base_date + datetime.timedelta(days=1),
            )
            current_base_date = new_base_date

            self._wrapper.logger.trace(
                "Datetime for next `{sun_event}` sun event: {sun_event_datetime}. Delta: {delta}",
                sun_event=sun_event,
                sun_event_datetime=new_sun_event_datetime,
                delta=delta,
            )

            try:
                # Reuse the original callback_id so the id returned to the caller
                # stays valid and cancellable across days.
                self.__register.add_scheduler_callback(
                    self._wrapper,
                    scheduled_callback,
                    new_sun_event_datetime,
                    new_sun_event_datetime,
                    reuse_callback_id=callback_id,
                )
            except Exception as e:
                self._wrapper.logger.exception(
                    "Failed to schedule next sun event for callback_id: {callback_id}",
                    e,
                    callback_id=callback_id,
                )

            # Evaluate guard before invoking the user callback.
            if _when_guard is not None:
                guard_passed = await evaluate_when(_when_guard, hass=self.__hass)
                if not guard_passed:
                    self._wrapper.record_skipped_filtered(
                        callback_id,
                        reason=f"when= guard {_when_guard!r} returned False",
                        args=callback_args,
                        kwargs=dict(callback_kwargs),
                    )
                    return

            await instrumented_callback(callback_id, *callback_args, **callback_kwargs)

        return self.__register.add_scheduler_callback(
            self._wrapper,
            scheduled_callback,
            sun_event_datetime,
            sun_event_datetime,
        )

    def run_at(
        self,
        callback: Callable[P, None | Awaitable[None]],
        datetime: datetime.datetime,
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str:
        # Pop the reserved ``when=`` kwarg before forwarding.
        # Declaring ``when`` after ``*P.args`` is a ParamSpec constraint violation;
        # callers pass it as a kwarg that we intercept here.
        _raw_when: WhenSpec = callback_kwargs.pop("when", None)  # type: ignore[assignment]
        _when_guard = _normalize_when(_raw_when)
        return self._run_at_impl(callback, datetime, *callback_args, _when_guard=_when_guard, **callback_kwargs)

    def _run_at_impl(
        self,
        callback: Callable[..., None | Awaitable[None]],
        datetime: datetime.datetime,
        *callback_args: Any,  # noqa: ANN401 - internal impl; ParamSpec disallows _when_guard between *P.args/**P.kwargs
        _when_guard: Condition | None = None,
        **callback_kwargs: Any,  # noqa: ANN401
    ) -> str:
        context_logger.set(self._wrapper.logger)
        instrumented_callback = self._wrapper.instrument_app_callback(callback)

        @self._wrapper.handle_exception_and_logging(callback)
        async def scheduled_callback(callback_id: str) -> None:
            self._wrapper.logger.trace(
                "Calling Timer Callback: {callback_name}",
                callback_name=get_callback_name(callback),
            )

            # Evaluate the guard before invoking the user callback.
            if _when_guard is not None:
                guard_passed = await evaluate_when(_when_guard, hass=self.__hass)
                if not guard_passed:
                    self._wrapper.record_skipped_filtered(
                        callback_id,
                        reason=f"when= guard {_when_guard!r} returned False",
                        args=callback_args,
                        kwargs=dict(callback_kwargs),
                    )
                    self.cancel_callback(callback_id)
                    return

            await instrumented_callback(callback_id, *callback_args, **callback_kwargs)

            # DateTrigger jobs are removed from APScheduler after they
            # fire, but the SchedulerCallbackRegistration entry in
            # ``app_wrapper.scheduler_callbacks`` (and
            # ``__callback_to_wrapper_mappings``) was never pruned, causing
            # unbounded memory growth for apps that call run_at/run_in in a
            # loop.  Self-cancel here to remove the registration entry.
            # ``cancel_callback`` calls ``remove_job`` on the APScheduler side
            # as well; the resulting ``JobLookupError`` is swallowed inside
            # ``__cancel_single_scheduler_callback``, so this is safe.
            self.cancel_callback(callback_id)

        current_date = get_datetime_now_with_config_timezone()

        if datetime < current_date:
            msg = f"Cannot schedule a callback in the past (datetime={datetime}, current_time={current_date})."
            raise DomovoySchedulerError(msg)

        return self.__register.add_scheduler_callback(
            self._wrapper,
            scheduled_callback,
            datetime,
            datetime,
        )

    def __next_daily_occurrence(
        self,
        target_time: datetime.time,
        *,
        after: datetime.datetime,
    ) -> datetime.datetime:
        """Next wall-clock occurrence of ``target_time`` strictly after ``after``.

        Anchored to the calendar date in the config timezone and rebuilt with
        ``datetime.combine`` on each call, so the fire time tracks wall-clock
        across DST transitions instead of drifting by the transition offset.
        """
        tz = _get_config_zoneinfo()
        candidate = datetime.datetime.combine(after.date(), target_time, tzinfo=tz)
        if candidate <= after:
            candidate = datetime.datetime.combine(
                after.date() + datetime.timedelta(days=1),
                target_time,
                tzinfo=tz,
            )
        return candidate

    def run_daily(
        self,
        callback: Callable[P, None | Awaitable[None]],
        time: datetime.time | str | Sequence[datetime.time | str] = "now",
        days: Sequence[str] | str | None = None,
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str | list[str]:
        """Schedule ``callback`` to fire every day at one or more times.

        Extensions:

        ``time`` accepts a single value (``datetime.time`` or ``"HH:MM:SS"``
        string) **or a list** of times. When a list is supplied one registration
        is created per time and a list of callback ids is returned.

        ``days`` accepts a sequence (or comma-separated string) of weekday
        names/abbreviations (``"mon"``, ``"monday"``, ``"0"``-``"6"``).  When
        supplied, APScheduler's ``day_of_week`` cron field is used so excluded
        days are **never woken** — the scheduler itself owns the day-of-week
        constraint rather than a runtime guard inside the callback.

        When neither ``days`` nor a list ``time`` is used the original
        wall-clock reschedule path is preserved
        unchanged.

        ``when=`` accepts a condition (or list of conditions) that
        is evaluated at each fire time; the callback is suppressed and a
        ``SKIPPED_FILTERED`` history entry is recorded when the guard returns
        ``False``.
        """
        # Pop the reserved ``when=`` kwarg before any delegation.
        # Declaring ``when`` after ``*P.args`` is a ParamSpec constraint violation;
        # callers pass it as a kwarg that we intercept here.
        _raw_when: WhenSpec = callback_kwargs.pop("when", None)  # type: ignore[assignment]
        _when_guard = _normalize_when(_raw_when)

        context_logger.set(self._wrapper.logger)

        # --- Normalise the time argument(s) ---------------------------------
        def _to_time(t: datetime.time | str) -> datetime.time:
            if isinstance(t, datetime.time):
                return t
            if t == "now":
                return _now_in_config_tz().time()
            return parse(t).time()

        if isinstance(time, (list, tuple)):
            # Multi-time: register one callback per requested time.
            # Return a list of ids so each can be cancelled independently.
            times_list = [_to_time(t) for t in time]
            ids: list[str] = []
            for t in times_list:
                # Pass the already-normalised guard via internal kwarg so we don't
                # re-normalize on each recursive call.
                cid = self._run_daily_impl(
                    callback,
                    t,
                    *callback_args,
                    days=days,
                    _when_guard=_when_guard,
                    **callback_kwargs,
                )
                # Recursive call always returns str (single time + no list).
                ids.append(cid)  # type: ignore[arg-type]
            return ids

        # Single-time path — delegate to the internal implementation.
        return self._run_daily_impl(
            callback,
            _to_time(time),  # type: ignore[arg-type]
            *callback_args,
            days=days,
            _when_guard=_when_guard,
            **callback_kwargs,
        )

    def _run_daily_impl(
        self,
        callback: Callable[..., None | Awaitable[None]],
        time: datetime.time,
        *callback_args: Any,  # noqa: ANN401 - internal impl; ParamSpec disallows _when_guard between *P.args/**P.kwargs
        days: Sequence[str] | str | None = None,
        _when_guard: Condition | None = None,
        **callback_kwargs: Any,  # noqa: ANN401
    ) -> str:
        """Schedule callback for a single daily time with a pre-normalised when-guard.

        Accepts a pre-normalized ``_when_guard`` so the multi-time path in
        ``run_daily`` can delegate without re-parsing the ``when=`` kwarg on each
        iteration.
        """
        target_time = time

        # --- days= path: use a CronTrigger so excluded days are never fired --
        if days is not None:
            tz = _get_config_zoneinfo()
            try:
                trigger = _build_daily_cron_trigger(target_time, days, tz)
            except Exception as e:
                msg = f"Invalid days= specification for run_daily: {e}"
                raise DomovoySchedulerError(msg) from e

            instrumented_callback = self._wrapper.instrument_app_callback(callback)

            @self._wrapper.handle_exception_and_logging(callback)
            async def cron_daily_callback(callback_id: str) -> None:
                self._wrapper.logger.trace(
                    "Calling Daily (Cron) Callback: {callback_name}",
                    callback_name=get_callback_name(callback),
                )
                # Evaluate guard before invoking.
                if _when_guard is not None:
                    guard_passed = await evaluate_when(_when_guard, hass=self.__hass)
                    if not guard_passed:
                        self._wrapper.record_skipped_filtered(
                            callback_id,
                            reason=f"when= guard {_when_guard!r} returned False",
                            args=callback_args,
                            kwargs=dict(callback_kwargs),
                        )
                        return
                await instrumented_callback(callback_id, *callback_args, **callback_kwargs)

            return self.__register.add_scheduler_callback(
                self._wrapper,
                cron_daily_callback,
                trigger,
                None,  # CronTrigger computes next_run_time itself
            )

        # --- Original path: manual wall-clock reschedule -
        instrumented_callback = self._wrapper.instrument_app_callback(callback)

        @self._wrapper.handle_exception_and_logging(callback)
        async def daily_callback(callback_id: str) -> None:
            self._wrapper.logger.trace(
                "Calling Daily Callback: {callback_name}",
                callback_name=get_callback_name(callback),
            )

            # Reschedule the next wall-clock occurrence before running the user
            # callback, reusing the same callback_id so the id returned to the
            # caller stays valid and cancellable across days.
            #
            # Anchor the "after" at max(now, today's target) so a scheduler that
            # dispatches marginally EARLY (misfire/jitter/coalescing, now still
            # < target) advances to tomorrow rather than re-scheduling today —
            # which would fire the daily callback twice in one day.
            now_ctz = _now_in_config_tz()
            todays_target = datetime.datetime.combine(
                now_ctz.date(),
                target_time,
                tzinfo=_get_config_zoneinfo(),
            )
            next_occurrence = self.__next_daily_occurrence(
                target_time,
                after=max(now_ctz, todays_target),
            )
            try:
                self.__register.add_scheduler_callback(
                    self._wrapper,
                    daily_callback,
                    next_occurrence,
                    next_occurrence,
                    reuse_callback_id=callback_id,
                )
            except Exception as e:
                self._wrapper.logger.exception(
                    "Failed to schedule next daily occurrence for callback_id: {callback_id}",
                    e,
                    callback_id=callback_id,
                )

            # Evaluate guard before invoking the user callback.
            if _when_guard is not None:
                guard_passed = await evaluate_when(_when_guard, hass=self.__hass)
                if not guard_passed:
                    self._wrapper.record_skipped_filtered(
                        callback_id,
                        reason=f"when= guard {_when_guard!r} returned False",
                        args=callback_args,
                        kwargs=dict(callback_kwargs),
                    )
                    return

            await instrumented_callback(callback_id, *callback_args, **callback_kwargs)

        first_occurrence = self.__next_daily_occurrence(
            target_time,
            after=_now_in_config_tz(),
        )

        return self.__register.add_scheduler_callback(
            self._wrapper,
            daily_callback,
            first_occurrence,
            first_occurrence,
        )

    def run_cron(
        self,
        expr: str,
        callback: Callable[P, None | Awaitable[None]],
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str:
        """Schedule ``callback`` via a standard 5-field crontab expression.

        Full cron escape hatch.

        Supported syntax (5 space-separated fields)::

            ┌─────────── minute (0-59)
            │  ┌──────── hour (0-23)
            │  │  ┌───── day of month (1-31)
            │  │  │  ┌── month (1-12 or jan-dec)
            │  │  │  │  ┌─ day of week (0-6, mon-sun, or mon/tue/…)
            │  │  │  │  │
            *  *  *  *  *

        Special syntax:
          - ``*``   — every unit
          - ``*/n`` — every n-th unit (step)
          - ``a-b`` — range
          - ``a,b`` — list

        Examples::

            "*/15 8-18 * * 1-5"   # every 15 min, 8 am-6 pm, weekdays only
            "0 7 * * mon-fri"     # 7:00 AM weekdays
            "0 0 1 * *"           # midnight on the 1st of every month

        The expression is evaluated in the **configured timezone** so DST
        wall-clock semantics are preserved.

        Raises ``DomovoySchedulerError`` immediately at registration if
        ``expr`` is not a valid 5-field crontab expression.

        ``when=`` accepts a condition (or list of conditions)
        evaluated at fire time; the callback is suppressed on ``False``.
        """
        # Pop the reserved ``when=`` kwarg before any use.
        _raw_when: WhenSpec = callback_kwargs.pop("when", None)  # type: ignore[assignment]
        _when_guard = _normalize_when(_raw_when)

        context_logger.set(self._wrapper.logger)

        tz = _get_config_zoneinfo()

        try:
            trigger = CronTrigger.from_crontab(expr, timezone=tz)
        except Exception as e:
            msg = f"Invalid cron expression {expr!r}: {e}"
            raise DomovoySchedulerError(msg) from e

        instrumented_callback = self._wrapper.instrument_app_callback(callback)

        @self._wrapper.handle_exception_and_logging(callback)
        async def cron_callback(callback_id: str) -> None:
            self._wrapper.logger.trace(
                "Calling Cron Callback: {callback_name}",
                callback_name=get_callback_name(callback),
            )
            # Evaluate guard before invoking.
            if _when_guard is not None:
                guard_passed = await evaluate_when(_when_guard, hass=self.__hass)
                if not guard_passed:
                    self._wrapper.record_skipped_filtered(
                        callback_id,
                        reason=f"when= guard {_when_guard!r} returned False",
                        args=callback_args,
                        kwargs=dict(callback_kwargs),
                    )
                    return
            await instrumented_callback(callback_id, *callback_args, **callback_kwargs)

        return self.__register.add_scheduler_callback(
            self._wrapper,
            cron_callback,
            trigger,
            None,  # CronTrigger owns next_run_time computation
        )

    def run_hourly(
        self,
        callback: Callable[P, None | Awaitable[None]],
        start: datetime.datetime | str = "now",
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str:
        # Pop the reserved ``when=`` kwarg before delegating.
        _raw_when: WhenSpec = callback_kwargs.pop("when", None)  # type: ignore[assignment]
        _when_guard = _normalize_when(_raw_when)
        return self._run_every_impl(
            Interval(hours=1),
            callback,
            start,
            *callback_args,
            _when_guard=_when_guard,
            **callback_kwargs,
        )

    def run_minutely(
        self,
        callback: Callable[P, None | Awaitable[None]],
        start: datetime.datetime | str = "now",
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str:
        # Pop the reserved ``when=`` kwarg before delegating.
        _raw_when: WhenSpec = callback_kwargs.pop("when", None)  # type: ignore[assignment]
        _when_guard = _normalize_when(_raw_when)
        return self._run_every_impl(
            Interval(minutes=1),
            callback,
            start,
            *callback_args,
            _when_guard=_when_guard,
            **callback_kwargs,
        )

    def run_secondly(
        self,
        callback: Callable[P, None | Awaitable[None]],
        start: datetime.datetime | str = "now",
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str:
        # Pop the reserved ``when=`` kwarg before delegating.
        _raw_when: WhenSpec = callback_kwargs.pop("when", None)  # type: ignore[assignment]
        _when_guard = _normalize_when(_raw_when)
        return self._run_every_impl(
            Interval(seconds=1),
            callback,
            start,
            *callback_args,
            _when_guard=_when_guard,
            **callback_kwargs,
        )

    def run_every(
        self,
        interval: Interval | datetime.timedelta | str,
        callback: Callable[P, None | Awaitable[None]],
        start: datetime.datetime | str = "now",
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str:
        # Pop the reserved ``when=`` kwarg before forwarding.
        # Declaring ``when`` after ``*P.args`` is a ParamSpec constraint violation;
        # callers pass it as a kwarg that we intercept here.
        _raw_when: WhenSpec = callback_kwargs.pop("when", None)  # type: ignore[assignment]
        _when_guard = _normalize_when(_raw_when)
        return self._run_every_impl(
            interval,
            callback,
            start,
            *callback_args,
            _when_guard=_when_guard,
            **callback_kwargs,
        )

    def _run_every_impl(
        self,
        interval: Interval | datetime.timedelta | str,
        callback: Callable[..., None | Awaitable[None]],
        start: datetime.datetime | str = "now",
        *callback_args: Any,  # noqa: ANN401 - internal impl; ParamSpec disallows _when_guard between *P.args/**P.kwargs
        _when_guard: Condition | None = None,
        **callback_kwargs: Any,  # noqa: ANN401
    ) -> str:
        context_logger.set(self._wrapper.logger)
        instrumented_callback = self._wrapper.instrument_app_callback(callback)

        # Coerce timedelta and string inputs to Interval.
        coerced_interval = to_interval(interval)

        if not coerced_interval.is_valid():
            raise DomovoySchedulerError(
                "Cannot schedule a callback with an empty interval",
            )

        if start == "now":
            start = _now_in_config_tz()
        elif isinstance(start, str):
            start = parse(start)

        self._wrapper.logger.trace(
            "Configuring run_every callback with interval: `{interval}` starting at `{start}`",
            interval=coerced_interval,
            start=start,
        )

        @self._wrapper.handle_exception_and_logging(callback)
        async def timer_callback(callback_id: str) -> None:
            # Use the safe callback-name helper: plain functions, lambdas and
            # functools.partial objects have no ``__self__``, so the old
            # unconditional ``callback.__self__`` access raised AttributeError on
            # every tick and the user callback never ran.
            self._wrapper.logger.trace(
                "Calling Timer Callback: {callback_name}",
                callback_name=get_callback_name(callback),
            )

            # Evaluate the guard before invoking the user callback.
            if _when_guard is not None:
                guard_passed = await evaluate_when(_when_guard, hass=self.__hass)
                if not guard_passed:
                    self._wrapper.record_skipped_filtered(
                        callback_id,
                        reason=f"when= guard {_when_guard!r} returned False",
                        args=callback_args,
                        kwargs=dict(callback_kwargs),
                    )
                    return

            await instrumented_callback(callback_id, *callback_args, **callback_kwargs)

        return self.__register.add_scheduler_callback(
            self._wrapper,
            timer_callback,
            coerced_interval,
            start,
        )

    # --- Entity-group aggregate listeners --------------------

    def listen_group(
        self,
        group: EntityGroup,
        callback: Callable[..., None | Awaitable[None]],
        *,
        when: Callable[[EntityGroup], bool],
    ) -> list[str]:
        """Listen for edge-triggered changes in an entity-group aggregate.

        Registers a :meth:`listen_state` on every member of *group* and fires
        *callback* **once** when the truth value of *when(group)* flips —
        i.e. when the predicate transitions ``False → True`` (the group
        "enters" the aggregate condition).  Member changes that do not flip the
        predicate produce no callback; member changes that flip it produce
        exactly one callback regardless of how many members changed
        simultaneously.

        Cleanup is automatic: the underlying per-member listeners are owned by
        the app wrapper and cancelled on app termination or hot-reload via the
        normal ``cancel_callback`` path — no extra teardown is required.

        **Signature of callback:**

        The callback receives no arguments (it already has a reference to
        *group* and can re-evaluate aggregates inside the handler)::

            async def on_all_closed() -> None:
                self.log.info("All doors closed!")

        Args:
            group: The :class:`~domovoy.plugins.hass.entity_group.EntityGroup`
                whose members to watch.
            callback: Called once each time *when* flips from ``False`` to
                ``True``.  Sync or async; no parameters.
            when: A callable taking the group and returning a bool.  The
                callback fires on ``False → True`` transitions; it does NOT
                fire when the condition becomes ``False`` again.  Example::

                    when=lambda g: g.all("off")     # fires once, last door closed
                    when=lambda g: g.any("on")      # fires once, first door opened
                    when=lambda g: g.count_where("on") >= 2  # fires once, 2+ doors open

        Returns:
            List of per-member callback IDs (one per group member).  Cancel
            them ALL with :meth:`cancel_callback` to unregister the group
            listener early; cancelling only some leaves the remaining members
            still driving the aggregate.

        Example::

            doors = self.hass.group([
                e.binary_sensor.front_door,
                e.binary_sensor.back_door,
                e.binary_sensor.garage_door,
            ])

            # Fires once when the LAST door closes (all → "off")
            self.callbacks.listen_group(
                doors,
                self.on_all_doors_closed,
                when=lambda g: g.all("off"),
            )

            # Fires once when the FIRST door opens (any → "on")
            self.callbacks.listen_group(
                doors,
                self.on_any_door_open,
                when=lambda g: g.any("on"),
            )

        """
        context_logger.set(self._wrapper.logger)

        # Compute the initial truth value so False→True edges are detected
        # relative to the state at registration time. All per-member listeners
        # share this closure variable, which is what dedupes the aggregate: by
        # the time the second member of a simultaneous burst is delivered, the
        # predicate is already recorded as True and no second fire happens.
        last_truth: bool = when(group)

        async def _on_member_change(
            entity_id: EntityID,  # noqa: ARG001 - fixed listener signature
            attribute: str,  # noqa: ARG001
            old: HassValue,  # noqa: ARG001
            new: HassValue,  # noqa: ARG001
        ) -> None:
            nonlocal last_truth
            current = when(group)
            fire = current and not last_truth
            last_truth = current
            if fire:
                # Predicate just flipped False → True: fire exactly once.
                result = callback()
                if inspect.isawaitable(result):
                    await result

        set_callback_true_information(_on_member_change, callback)
        return self.listen_attribute_extended(
            group.entities,
            "state",
            _on_member_change,
        )

    # --- Calendar scheduling -------------------

    def run_on_calendar_event(
        self,
        calendar: EntityID,
        callback: Callable[..., None | Awaitable[None]],
        *,
        offset: Interval | datetime.timedelta | str | None = None,
        match: Callable[[Any], bool] | None = None,
        lookahead: Interval | datetime.timedelta | str = _CALENDAR_HA_LOOKAHEAD_DEFAULT,
        refresh: Interval | datetime.timedelta | str = _CALENDAR_REFRESH_DEFAULT,
    ) -> str:
        """Schedule *callback* to fire near each Home Assistant calendar event.

        Polls the HA ``calendar/get_events`` command every *refresh* interval,
        inspects the returned events that start within the next *lookahead*
        window, and arms a one-shot :meth:`run_at` timer for each event that
        has not already been armed (deduplication is by ``(uid, start)`` or
        ``(summary, start)`` when uid is absent).  The timer fires at
        ``event.start + offset`` (or ``event.start`` when *offset* is ``None``).

        Recurring events re-arm automatically: when the one-shot fires it
        removes the dedup key, so the next poll can arm the next occurrence.

        Args:
            calendar: HA calendar entity (e.g. ``calendar.family``).
            callback: Sync or async callable.  Receives ``event`` as a
                keyword argument when the parameter is named ``event``; called
                with no args otherwise.
            offset: Optional time offset relative to the event start (negative
                = before, positive = after). Accepts an :class:`~domovoy.applications.types.Interval`,
                :class:`datetime.timedelta`, or parseable string.
            match: Optional predicate; only events for which ``match(event)``
                returns True are armed.
            lookahead: How far ahead to look for events on each poll.
            refresh: How often to re-poll the calendar.

        Returns:
            The callback id of the periodic refresh timer, usable with
            :meth:`cancel_callback`.

        Raises:
            DomovoyHassNotEnabledError: If called when HA is not configured.

        """
        from domovoy.plugins.hass.calendar import CalendarEvent  # noqa: PLC0415

        if self.__hass is None:
            from domovoy.core.errors import DomovoyHassNotEnabledError  # noqa: PLC0415

            raise DomovoyHassNotEnabledError

        offset_td = to_interval(offset).to_timedelta() if offset is not None else datetime.timedelta(0)
        lookahead_td = to_interval(lookahead).to_timedelta()

        # Per-registration dedup set; key = (uid, start) or (summary, start).
        _armed: set[_CalendarDedupeKey] = set()

        sig = inspect.signature(callback)
        params = sig.parameters
        _has_event_param = "event" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

        async def _poll_and_arm() -> None:
            now = _now_in_config_tz()
            window_end = now + lookahead_td
            try:
                events: list[CalendarEvent] = await self.__hass.get_calendar_events(  # type: ignore[union-attr]
                    calendar,
                    now,
                    window_end,
                )
            except Exception:
                self._wrapper.logger.warning(
                    "run_on_calendar_event: failed to fetch calendar events for {calendar}",
                    calendar=str(calendar),
                )
                return

            for event in events:
                if match is not None and not match(event):
                    continue

                fire_at = event.start + offset_td
                dedup_key = _calendar_dedup_key(event)

                # Skip if already in the past or already armed.
                if fire_at <= now or dedup_key in _armed:
                    continue

                _armed.add(dedup_key)

                # Capture loop variables.
                _event: CalendarEvent = event
                _key = dedup_key
                _fire_at = fire_at

                async def _event_callback(
                    _armed_ref: set[_CalendarDedupeKey] = _armed,
                    _k: _CalendarDedupeKey = _key,
                    _ev: CalendarEvent = _event,
                ) -> None:
                    _armed_ref.discard(_k)
                    result = callback(event=_ev) if _has_event_param else callback()
                    if inspect.isawaitable(result):
                        await result

                set_callback_true_information(_event_callback, callback)

                try:
                    self.run_at(_event_callback, _fire_at)
                except Exception:
                    # fire_at may be in the past due to clock skew; discard the key.
                    _armed.discard(_key)

        set_callback_true_information(_poll_and_arm, callback)
        return self._run_every_impl(to_interval(refresh), _poll_and_arm, _now_in_config_tz())

    def listen_calendar(
        self,
        ics_url: str,
        callback: Callable[..., None | Awaitable[None]],
        *,
        offset: Interval | datetime.timedelta | str | None = None,
        match: Callable[[Any], bool] | None = None,
        lookahead: Interval | datetime.timedelta | str = _CALENDAR_ICS_LOOKAHEAD_DEFAULT,
        refresh: Interval | datetime.timedelta | str = _CALENDAR_REFRESH_DEFAULT,
    ) -> str:
        """Schedule *callback* near each event from a remote ICS (iCalendar) feed.

        Fetches and parses the ICS file at *ics_url* every *refresh* interval,
        then arms a one-shot :meth:`run_at` timer for each event that starts
        within the *lookahead* window and has not already been armed.

        This path does **not** require Home Assistant. It works in standalone
        mode and uses the engine's shared :class:`~domovoy.plugins.http.HttpPlugin`
        session.

        The *ics_url* can be a :class:`~domovoy.core.services.secrets.secret_ref.SecretRef` instance
        whose ``.value`` is the URL string — resolved lazily so vault hot-reload
        rotates the URL without restarting apps.

        Args:
            ics_url: HTTP(S) URL of the ICS feed, or a
                :class:`~domovoy.core.services.secrets.secret_ref.SecretRef` whose
                resolved value is the URL.
            callback: Sync or async callable.  Receives ``event`` as a
                keyword argument when the parameter is named ``event``; called
                with no args otherwise.
            offset: Optional time offset relative to the event start.
            match: Optional predicate; only events for which ``match(event)``
                returns True are armed.
            lookahead: How far ahead to look for events on each poll.
            refresh: How often to re-fetch the ICS feed.

        Returns:
            The callback id of the periodic refresh timer.

        """
        from domovoy.plugins.hass.calendar import CalendarEvent  # noqa: PLC0415
        from domovoy.plugins.hass.ics_parser import parse_ics  # noqa: PLC0415

        offset_td = to_interval(offset).to_timedelta() if offset is not None else datetime.timedelta(0)
        lookahead_td = to_interval(lookahead).to_timedelta()

        _armed: set[_CalendarDedupeKey] = set()

        sig = inspect.signature(callback)
        params = sig.parameters
        _has_event_param = "event" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

        async def _ics_poll() -> None:
            from domovoy.core.services.secrets.secret_ref import SecretRef  # noqa: PLC0415

            url = ics_url.value if isinstance(ics_url, SecretRef) else ics_url  # type: ignore[union-attr]

            now = _now_in_config_tz()
            window_end = now + lookahead_td

            try:
                response = await self.__http.request("GET", url)  # type: ignore[union-attr]
                content = response.content
            except Exception:
                self._wrapper.logger.warning(
                    "listen_calendar: failed to fetch ICS feed from {url}",
                    url=url,
                )
                return

            config_tz = _get_config_zoneinfo()
            try:
                events: list[CalendarEvent] = parse_ics(
                    content,
                    start=now,
                    end=window_end,
                    config_tz=config_tz,
                )
            except Exception:
                self._wrapper.logger.warning(
                    "listen_calendar: failed to parse ICS content from {url}",
                    url=url,
                )
                return

            for event in events:
                if match is not None and not match(event):
                    continue

                fire_at = event.start + offset_td
                dedup_key = _calendar_dedup_key(event)

                if fire_at <= now or dedup_key in _armed:
                    continue

                _armed.add(dedup_key)

                _event: CalendarEvent = event
                _key = dedup_key
                _fire_at = fire_at

                async def _event_callback(
                    _armed_ref: set[_CalendarDedupeKey] = _armed,
                    _k: _CalendarDedupeKey = _key,
                    _ev: CalendarEvent = _event,
                ) -> None:
                    _armed_ref.discard(_k)
                    result = callback(event=_ev) if _has_event_param else callback()
                    if inspect.isawaitable(result):
                        await result

                set_callback_true_information(_event_callback, callback)

                try:
                    self.run_at(_event_callback, _fire_at)
                except Exception:
                    _armed.discard(_key)

        set_callback_true_information(_ics_poll, callback)
        return self._run_every_impl(to_interval(refresh), _ics_poll, _now_in_config_tz())

    # --- Scheduled API polling into entities ------------------

    def poll_into(
        self,
        *,
        url: str,
        target: PollTarget,
        every: Interval | datetime.timedelta | str,
        into: type[Any] | None = None,
        extract: Callable[[Any], HassValue] | None = None,
        on_error: PollErrorPolicy = DEFAULT_POLL_ERROR_POLICY,
        bearer: Any | None = None,  # noqa: ANN401 - SecretValue (str | SecretRef); Any avoids a runtime http import
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        timeout: Interval | None = None,
        retries: Retry | None = None,
        start: datetime.datetime | str = "now",
    ) -> str:
        """Poll a JSON API on a schedule and keep a ServEnt entity updated.

        Every *every* interval, fetch *url* via the outbound HTTP plugin
        (:meth:`~domovoy.plugins.http.HttpPlugin.get_json`), optionally parse
        the response into the pyserde dataclass *into*, apply *extract* to
        obtain the value, and write it to *target* with ``set_to``.

        Error policy: any failure in the fetch/parse/extract/write pipeline is
        logged (never raised into the app) and counted. After
        ``on_error.mark_unavailable_after`` *consecutive* failures the target
        entity is marked ``unavailable`` (once per failure streak). The next
        successful poll writes a state again, which restores availability
        automatically and resets the failure counter.

        Example::

            price = await self.servents.create_sensor(
                "kwh_price", "Electricity Price", unit_of_measurement="¢/kWh",
            )
            self.callbacks.poll_into(
                url="https://api.utility.com/price/now",
                into=PriceResponse,                 # pyserde dataclass
                extract=lambda p: p.cents_per_kwh,
                target=price,
                every=Interval(minutes=15),
                on_error=PollErrorPolicy(mark_unavailable_after=3),
                bearer=SecretRef("utility_api_key"),
            )

        Args:
            url: HTTP(S) URL to poll.
            target: ServEnt entity wrapper to update; anything with
                ``set_to``/``set_unavailable`` (see
                :class:`~domovoy.plugins.callbacks.poll_into.PollTarget`).
            every: Polling interval (:class:`~domovoy.applications.types.Interval`,
                ``timedelta``, or parseable string like ``"15m"``).
            into: Optional pyserde ``@deserialize`` dataclass the JSON response
                is parsed into before extraction.
            extract: Optional callable mapping the (parsed) payload to the
                value written to the entity. When ``None``, the payload itself
                is written.
            on_error: Failure policy; see
                :class:`~domovoy.plugins.callbacks.poll_into.PollErrorPolicy`.
            bearer: Optional bearer token (``str`` or ``SecretRef``) forwarded
                to the HTTP plugin; ``SecretRef`` resolves lazily per request.
            headers: Optional extra request headers.
            params: Optional query parameters.
            timeout: Optional per-request timeout (HTTP plugin default: 30s).
            retries: Optional per-request :class:`~domovoy.applications.types.Retry`
                policy applied by the HTTP plugin *within* one poll cycle.
            start: When the first poll fires (defaults to now).

        Returns:
            The scheduler callback id of the polling timer; cancel it with
            :meth:`cancel_callback` to stop polling.

        Raises:
            DomovoySchedulerError: If *every* is not a positive interval.

        """
        if self.__http is None:
            msg = "poll_into requires the outbound HTTP plugin, which is not available"
            raise DomovoySchedulerError(msg)

        unavailable_threshold = max(1, on_error.mark_unavailable_after)

        # Mutable failure-streak state shared across poll cycles. ``marked``
        # ensures set_unavailable is issued once per streak instead of on
        # every failed cycle past the threshold.
        state = {"consecutive_failures": 0, "marked": False}

        async def _poll() -> None:
            try:
                payload = await self.__http.get_json(  # type: ignore[union-attr]
                    url,
                    into=into,
                    params=params,
                    headers=headers,
                    bearer=bearer,
                    timeout=timeout,
                    retries=retries,
                )
                value = extract(payload) if extract is not None else payload
                await target.set_to(value)
            except Exception as exc:
                state["consecutive_failures"] += 1
                self._wrapper.logger.warning(
                    "poll_into: poll of {url} failed ({failures} consecutive): {error}",
                    url=url,
                    failures=state["consecutive_failures"],
                    error=str(exc),
                )
                if state["consecutive_failures"] >= unavailable_threshold and not state["marked"]:
                    try:
                        await target.set_unavailable()
                        state["marked"] = True
                    except Exception as unavailable_exc:
                        self._wrapper.logger.warning(
                            "poll_into: failed to mark target unavailable for {url}: {error}",
                            url=url,
                            error=str(unavailable_exc),
                        )
            else:
                # set_to restores availability; reset the streak.
                state["consecutive_failures"] = 0
                state["marked"] = False

        return self._run_every_impl(to_interval(every), _poll, start)


def wrap_entity_id_as_list(val: EntityID | Sequence[EntityID]) -> list[EntityID]:
    if isinstance(val, Sequence):
        return list(val)

    return [val]
