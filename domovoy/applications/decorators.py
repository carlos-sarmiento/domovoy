"""Declarative decorator API for Domovoy apps.

Decorators mark methods at class-definition time; ``_register_declarative_callbacks``
(called by the engine *after* ``initialize()`` returns) reads the recorded specs
and registers them through the normal ``CallbacksPlugin`` methods, so all
instrumentation, cleanup, filter, and rate-control plumbing is inherited for free.

Usage::

    from domovoy.applications.decorators import (
        on_state, on_attribute, on_event, on_webhook,
        daily, run_once, run_in, run_at, hourly, minutely, secondly, every,
        on_sun_event,
    )

    class Garage(AppBase[GarageConfig]):

        @on_state(lambda self: self.config.door_sensor, to="on", for_="5m")
        async def door_left_open(self, entity_id, new): ...

        @daily(time="22:30")
        async def nightly_check(self): ...

        @on_event("zwave_js_value_notification")
        async def on_zwave(self, data): ...

Key design decisions:

- Decorators store a ``_domovoy_callback_specs`` list on the function (not the
  class) and do NOT wrap the function, so decorated methods remain directly
  callable for unit-testing purposes.
- Validation that is cheap at class-definition time (e.g. mutual-exclusion of
  rate controls) is performed in the decorator and raises ``ValueError`` at
  import time.
- All kwargs that the underlying callbacks-plugin methods accept are forwarded
  verbatim; no shimming happens at the decorator level.
- Entity IDs (and times) in ``on_state``/``on_attribute`` accept either a
  concrete ``EntityID`` value or a ``Callable[[AppBase], EntityID]`` (a lambda
  or bound method receiving ``self``). The lambda is resolved at registration
  time (after ``initialize()``), so ``self.config`` is available.
- ``_register_declarative_callbacks`` should be called after ``initialize()``
  returns, by iterating over ``type(app).__mro__`` and collecting specs to
  support inheritance correctly (child overrides parent if the same method is
  inherited but not re-decorated).
"""

from __future__ import annotations

import datetime
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

from domovoy.applications.types import Interval

if TYPE_CHECKING:
    from domovoy.applications import AppBase
    from domovoy.plugins.callbacks import CallbacksPlugin
    from domovoy.plugins.callbacks.conditions import WhenSpec
    from domovoy.plugins.callbacks.listener_filters import FilterSpec
    from domovoy.plugins.callbacks.webhook_auth import RateLimit, WebhookAuthPolicy
    from domovoy.plugins.callbacks.webhook_data import AnyWebhookBodyType
    from domovoy.plugins.hass.types import EntityID

# Attribute name stamped onto decorated methods to store their specs.
_SPECS_ATTR = "_domovoy_callback_specs"

F = TypeVar("F", bound=Callable[..., Any])


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _stamp(func: F, spec: dict[str, Any]) -> F:
    """Append *spec* to ``func._domovoy_callback_specs`` without wrapping."""
    if not hasattr(func, _SPECS_ATTR):
        object.__setattr__(func, _SPECS_ATTR, [])
    getattr(func, _SPECS_ATTR).append(spec)
    return func


def _validate_rate_controls(debounce: object, throttle: object, cooldown: object) -> None:
    """Raise ValueError when more than one rate control is given at decoration time."""
    supplied = {
        k: v for k, v in (("debounce", debounce), ("throttle", throttle), ("cooldown", cooldown)) if v is not None
    }
    if len(supplied) > 1:
        msg = f"debounce=, throttle=, and cooldown= are mutually exclusive; got {sorted(supplied)}"
        raise ValueError(msg)


# ---------------------------------------------------------------------------
# State / attribute decorators
# ---------------------------------------------------------------------------


def on_state(
    entity: EntityID | Callable[[AppBase[Any]], EntityID | list[EntityID]],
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
) -> Callable[[F], F]:
    """Register a state-change listener via decorator.

    Equivalent to ``self.callbacks.listen_state(...)`` wired after
    ``initialize()`` returns so ``self.config`` is available for lambda
    entity arguments.

    The entity argument can be a concrete
    :class:`~domovoy.plugins.hass.types.EntityID`
    (or a list of them), or a callable (e.g. ``lambda self: self.config.sensor``)
    that receives the app instance and returns the entity/entities.

    All ``listen_state`` kwargs (``to=``, ``from_=``, ``for_=``, ``debounce=``,
    ``throttle=``, ``cooldown=``, ``immediate=``, ``oneshot=``, ``when=``) are
    forwarded verbatim.  ``when=`` accepts a condition guard — see
    ``domovoy.plugins.callbacks.conditions`` for the built-in helpers.

    Example::

        @on_state(lambda self: self.config.door_sensor, to="on", for_="5m")
        async def door_open(self, entity_id, new): ...

        @on_state(lambda self: self.hass.entities.light.kitchen, to="off")
        async def kitchen_off(self, new): ...

        @on_state(motion, to="on", when=TimeBetween("22:00", "06:00"))
        async def night_motion(self): ...
    """
    _validate_rate_controls(debounce, throttle, cooldown)

    def decorator(func: F) -> F:
        return _stamp(
            func,
            {
                "kind": "on_state",
                "entity": entity,
                "immediate": immediate,
                "oneshot": oneshot,
                "to": to,
                "from_": from_,
                "for_": for_,
                "debounce": debounce,
                "throttle": throttle,
                "cooldown": cooldown,
                "when": when,
            },
        )

    return decorator


def on_attribute(
    entity: EntityID | Callable[[AppBase[Any]], EntityID | list[EntityID]],
    attribute: str,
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
) -> Callable[[F], F]:
    """Register an attribute-change listener via decorator.

    Equivalent to ``self.callbacks.listen_attribute(entity, attribute, ...)``.
    ``when=`` accepts a condition guard.

    Example::

        @on_attribute(lambda self: self.config.light, "brightness", to=255)
        async def fully_bright(self, new): ...
    """
    _validate_rate_controls(debounce, throttle, cooldown)

    def decorator(func: F) -> F:
        return _stamp(
            func,
            {
                "kind": "on_attribute",
                "entity": entity,
                "attribute": attribute,
                "immediate": immediate,
                "oneshot": oneshot,
                "to": to,
                "from_": from_,
                "for_": for_,
                "debounce": debounce,
                "throttle": throttle,
                "cooldown": cooldown,
                "when": when,
            },
        )

    return decorator


# ---------------------------------------------------------------------------
# Event decorator
# ---------------------------------------------------------------------------


def on_event(
    events: str | list[str],
    *,
    oneshot: bool = False,
) -> Callable[[F], F]:
    """Register a HA-event listener via decorator.

    Equivalent to ``self.callbacks.listen_event(events, ...)``.

    Example::

        @on_event("zwave_js_value_notification")
        async def on_zwave(self, data): ...

        @on_event(["state_changed", "call_service"])
        async def on_bus(self, event_name, data): ...
    """

    def decorator(func: F) -> F:
        return _stamp(
            func,
            {
                "kind": "on_event",
                "events": events,
                "oneshot": oneshot,
            },
        )

    return decorator


# ---------------------------------------------------------------------------
# Webhook decorator
# ---------------------------------------------------------------------------


def on_webhook(
    path: str,
    body_type: AnyWebhookBodyType | None = None,
    *,
    auth: WebhookAuthPolicy | None = None,
    methods: list[str] | None = None,
    max_body_bytes: int | None = None,
    rate_limit: RateLimit | None = None,
) -> Callable[[F], F]:
    """Register an HTTP webhook endpoint via decorator.

    Equivalent to ``self.callbacks.listen_webhook(path, ...)``.

    Example::

        @on_webhook("push", body_type=PushPayload)
        async def on_push(self, body): ...

        @on_webhook("ping", methods=["GET", "POST"])
        async def on_ping(self, data): ...

        @on_webhook("data", max_body_bytes=65536)
        async def on_data(self, body): ...

        @on_webhook("sensor", rate_limit=RateLimit(requests=10, per=Interval(minutes=1)))
        async def on_sensor(self, body): ...
    """

    def decorator(func: F) -> F:
        return _stamp(
            func,
            {
                "kind": "on_webhook",
                "path": path,
                "body_type": body_type,
                "auth": auth,
                "methods": methods,
                "max_body_bytes": max_body_bytes,
                "rate_limit": rate_limit,
            },
        )

    return decorator


# ---------------------------------------------------------------------------
# Scheduling decorators
# ---------------------------------------------------------------------------


def daily(
    time: datetime.time | str | Callable[[AppBase[Any]], datetime.time | str] = "now",
    *,
    when: WhenSpec = None,
) -> Callable[[F], F]:
    """Schedule a daily callback via decorator.

    Equivalent to ``self.callbacks.run_daily(callback, time=...)``.
    ``when=`` accepts a condition guard.

    Example::

        @daily(time="22:30")
        async def nightly_check(self): ...

        @daily(time=lambda self: self.config.schedule_time)
        async def configurable_daily(self): ...
    """

    def decorator(func: F) -> F:
        return _stamp(
            func,
            {
                "kind": "daily",
                "time": time,
                "when": when,
            },
        )

    return decorator


def run_once(
    time: datetime.time | str | Callable[[AppBase[Any]], datetime.time | str],
) -> Callable[[F], F]:
    """Schedule a one-shot callback at a specific wall-clock time.

    Equivalent to ``self.callbacks.run_once(time, callback)``. Runs once at
    the given time today, or tomorrow if the time has already passed.

    Example::

        @run_once(time="06:00")
        async def morning_startup(self): ...
    """

    def decorator(func: F) -> F:
        return _stamp(
            func,
            {
                "kind": "run_once",
                "time": time,
            },
        )

    return decorator


def run_at(
    when: datetime.datetime | Callable[[AppBase[Any]], datetime.datetime],
) -> Callable[[F], F]:
    """Schedule a one-shot callback at an absolute datetime.

    Equivalent to ``self.callbacks.run_at(callback, datetime=...)``.

    Example::

        import datetime
        from zoneinfo import ZoneInfo

        @run_at(datetime.datetime(2026, 12, 25, 9, 0, tzinfo=ZoneInfo("America/New_York")))
        async def christmas_morning(self): ...
    """

    def decorator(func: F) -> F:
        return _stamp(
            func,
            {
                "kind": "run_at",
                "when": when,
            },
        )

    return decorator


def run_in(
    interval: Interval | datetime.timedelta | str | Callable[[AppBase[Any]], Interval | datetime.timedelta | str],
    *,
    when: WhenSpec = None,
) -> Callable[[F], F]:
    """Schedule a one-shot callback after an interval from app startup.

    Equivalent to ``self.callbacks.run_in(interval, callback)``.
    ``when=`` accepts a condition guard.

    Example::

        @run_in("30s")
        async def delayed_startup(self): ...

        @run_in(Interval(minutes=5))
        async def five_minutes_later(self): ...
    """

    def decorator(func: F) -> F:
        return _stamp(
            func,
            {
                "kind": "run_in",
                "interval": interval,
                "when": when,
            },
        )

    return decorator


def hourly(
    start: datetime.datetime | str | Callable[[AppBase[Any]], datetime.datetime | str] = "now",
    *,
    when: WhenSpec = None,
) -> Callable[[F], F]:
    """Schedule an hourly callback via decorator.

    Equivalent to ``self.callbacks.run_hourly(callback, start=...)``.
    ``when=`` accepts a condition guard.

    Example::

        @hourly()
        async def poll_hourly(self): ...
    """

    def decorator(func: F) -> F:
        return _stamp(
            func,
            {
                "kind": "hourly",
                "start": start,
                "when": when,
            },
        )

    return decorator


def minutely(
    start: datetime.datetime | str | Callable[[AppBase[Any]], datetime.datetime | str] = "now",
    *,
    when: WhenSpec = None,
) -> Callable[[F], F]:
    """Schedule a per-minute callback via decorator.

    Equivalent to ``self.callbacks.run_minutely(callback, start=...)``.
    ``when=`` accepts a condition guard.

    Example::

        @minutely()
        async def poll_minutely(self): ...
    """

    def decorator(func: F) -> F:
        return _stamp(
            func,
            {
                "kind": "minutely",
                "start": start,
                "when": when,
            },
        )

    return decorator


def secondly(
    start: datetime.datetime | str | Callable[[AppBase[Any]], datetime.datetime | str] = "now",
    *,
    when: WhenSpec = None,
) -> Callable[[F], F]:
    """Schedule a per-second callback via decorator.

    Equivalent to ``self.callbacks.run_secondly(callback, start=...)``.
    ``when=`` accepts a condition guard.

    Example::

        @secondly()
        async def poll_secondly(self): ...
    """

    def decorator(func: F) -> F:
        return _stamp(
            func,
            {
                "kind": "secondly",
                "start": start,
                "when": when,
            },
        )

    return decorator


def every(
    interval: Interval | datetime.timedelta | str | Callable[[AppBase[Any]], Interval | datetime.timedelta | str],
    start: datetime.datetime | str | Callable[[AppBase[Any]], datetime.datetime | str] = "now",
    *,
    when: WhenSpec = None,
) -> Callable[[F], F]:
    """Schedule a recurring callback at a fixed interval.

    Equivalent to ``self.callbacks.run_every(interval, callback, start=...)``.
    ``when=`` accepts a condition guard.

    Example::

        @every("5m")
        async def poll_every_5m(self): ...

        @every(Interval(hours=2), start="2026-01-01T00:00:00")
        async def biennial(self): ...
    """

    def decorator(func: F) -> F:
        return _stamp(
            func,
            {
                "kind": "every",
                "interval": interval,
                "start": start,
                "when": when,
            },
        )

    return decorator


def on_sun_event(
    sun_event: str,
    delta: Interval | None = None,
    *,
    when: WhenSpec = None,
) -> Callable[[F], F]:
    """Schedule a daily callback relative to a sun event.

    Equivalent to ``self.callbacks.run_daily_on_sun_event(...)``.

    ``sun_event`` is one of ``"dawn"``, ``"sunrise"``, ``"noon"``, ``"sunset"``,
    ``"dusk"``. ``when=`` accepts a condition guard.

    Example::

        @on_sun_event("sunset", delta=Interval(minutes=30))
        async def after_sunset(self): ...
    """

    def decorator(func: F) -> F:
        return _stamp(
            func,
            {
                "kind": "on_sun_event",
                "sun_event": sun_event,
                "delta": delta,
                "when": when,
            },
        )

    return decorator


# ---------------------------------------------------------------------------
# Registration engine
# ---------------------------------------------------------------------------


def _collect_specs(app: object) -> list[tuple[Callable[..., Any], dict[str, Any]]]:
    """Walk the MRO and collect all decorated callback specs.

    Return a list of ``(bound_method, spec)`` pairs in definition order,
    respecting MRO so a child's decorated method shadows a parent's.
    A method that appears multiple times in the MRO (via normal inheritance)
    is only included once — the version from the most-derived class that
    carries the ``_SPECS_ATTR``.

    A single method may carry **multiple** specs (stacked decorators); each spec
    produces an independent callback registration.
    """
    seen_names: set[str] = set()
    pairs: list[tuple[Callable[..., Any], dict[str, Any]]] = []

    for cls in type(app).__mro__:
        for name, obj in vars(cls).items():
            if name in seen_names:
                continue
            specs = getattr(obj, _SPECS_ATTR, None)
            if specs is None:
                continue
            seen_names.add(name)
            bound = getattr(app, name)
            pairs.extend((bound, spec) for spec in specs)

    return pairs


def _register_declarative_callbacks(app: object) -> None:
    """Register all decorator-marked callbacks for *app*.

    Call this after ``initialize()`` returns so that ``self.config`` is
    available for lambda-based entity / time arguments.

    All registrations go through the normal ``CallbacksPlugin`` methods, so
    they inherit all instrumentation and cleanup behaviour automatically.
    """
    from domovoy.core.logging import get_logger  # noqa: PLC0415

    log = get_logger(__name__)

    pairs = _collect_specs(app)
    if not pairs:
        return

    callbacks: CallbacksPlugin = app.callbacks  # type: ignore[attr-defined]

    for bound_method, spec in pairs:
        kind = spec["kind"]
        try:
            _dispatch_registration(app, callbacks, bound_method, spec, kind)
        except Exception as e:
            log.exception(
                "Failed to register declarative callback {kind!r} for method {name!r}: {err}",
                kind=kind,
                name=getattr(bound_method, "__name__", repr(bound_method)),
                err=str(e),
            )
            raise


def _resolve_start(
    start_or_callable: datetime.datetime | str | Callable[[AppBase[Any]], datetime.datetime | str],
    app: object,
) -> datetime.datetime | str:
    if callable(start_or_callable):
        return start_or_callable(app)  # type: ignore[arg-type]
    return start_or_callable


def _resolve_interval(
    interval_or_callable: (
        Interval | datetime.timedelta | str | Callable[[AppBase[Any]], Interval | datetime.timedelta | str]
    ),
    app: object,
) -> Interval | datetime.timedelta | str:
    if callable(interval_or_callable):
        return interval_or_callable(app)  # type: ignore[arg-type]
    return interval_or_callable


def _resolve_time(
    time_or_callable: datetime.time | str | Callable[[AppBase[Any]], datetime.time | str],
    app: object,
) -> datetime.time | str:
    if callable(time_or_callable):
        return time_or_callable(app)  # type: ignore[arg-type]
    return time_or_callable


def _dispatch_registration(
    app: object,
    callbacks: CallbacksPlugin,
    bound_method: Callable[..., Any],
    spec: dict[str, Any],
    kind: str,
) -> None:
    if kind == "on_state":
        raw_entity = spec["entity"]
        entity = raw_entity(app) if callable(raw_entity) else raw_entity
        callbacks.listen_state(
            entity,  # type: ignore[arg-type]
            bound_method,
            immediate=spec["immediate"],
            oneshot=spec["oneshot"],
            to=spec["to"],
            from_=spec["from_"],
            for_=spec["for_"],
            debounce=spec["debounce"],
            throttle=spec["throttle"],
            cooldown=spec["cooldown"],
            when=spec.get("when"),
        )

    elif kind == "on_attribute":
        raw_entity = spec["entity"]
        entity = raw_entity(app) if callable(raw_entity) else raw_entity
        callbacks.listen_attribute(
            entity,  # type: ignore[arg-type]
            spec["attribute"],
            bound_method,
            immediate=spec["immediate"],
            oneshot=spec["oneshot"],
            to=spec["to"],
            from_=spec["from_"],
            for_=spec["for_"],
            debounce=spec["debounce"],
            throttle=spec["throttle"],
            cooldown=spec["cooldown"],
            when=spec.get("when"),
        )

    elif kind == "on_event":
        callbacks.listen_event(
            spec["events"],
            bound_method,
            oneshot=spec["oneshot"],
        )

    elif kind == "on_webhook":
        callbacks.listen_webhook(
            spec["path"],
            bound_method,
            spec["body_type"],
            auth=spec["auth"],
            methods=spec["methods"],
            max_body_bytes=spec.get("max_body_bytes"),
            rate_limit=spec.get("rate_limit"),
        )

    elif kind == "daily":
        resolved_time = _resolve_time(spec["time"], app)
        callbacks.run_daily(bound_method, resolved_time, when=spec.get("when"))

    elif kind == "run_once":
        resolved_time = _resolve_time(spec["time"], app)
        if isinstance(resolved_time, str):
            from dateutil.parser import parse as parse_dt  # noqa: PLC0415

            resolved_time = parse_dt(resolved_time).time()
        callbacks.run_once(resolved_time, bound_method)

    elif kind == "run_at":
        raw_when = spec["when"]
        when = raw_when(app) if callable(raw_when) else raw_when
        callbacks.run_at(bound_method, when)  # type: ignore[arg-type]

    elif kind == "run_in":
        resolved_interval = _resolve_interval(spec["interval"], app)
        callbacks.run_in(resolved_interval, bound_method, when=spec.get("when"))

    elif kind == "hourly":
        resolved_start = _resolve_start(spec["start"], app)
        callbacks.run_hourly(bound_method, resolved_start, when=spec.get("when"))

    elif kind == "minutely":
        resolved_start = _resolve_start(spec["start"], app)
        callbacks.run_minutely(bound_method, resolved_start, when=spec.get("when"))

    elif kind == "secondly":
        resolved_start = _resolve_start(spec["start"], app)
        callbacks.run_secondly(bound_method, resolved_start, when=spec.get("when"))

    elif kind == "every":
        resolved_interval = _resolve_interval(spec["interval"], app)
        resolved_start = _resolve_start(spec["start"], app)
        callbacks.run_every(resolved_interval, bound_method, resolved_start, when=spec.get("when"))

    elif kind == "on_sun_event":
        callbacks.run_daily_on_sun_event(
            bound_method,
            spec["sun_event"],
            spec["delta"],
            when=spec.get("when"),
        )

    else:
        msg = f"Unknown declarative callback kind: {kind!r}"
        raise ValueError(msg)
