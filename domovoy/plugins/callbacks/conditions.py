"""Condition guards and predicate helpers.

Provides a small, composable library of guard predicates that can be passed as
``when=`` to any ``listen_state`` / ``listen_attribute`` / ``run_every`` /
``run_daily`` / etc. call, suppressing the callback when the predicate returns
``False`` at fire time.

All built-in condition classes implement the ``Condition`` protocol: a single
synchronous or asynchronous ``__call__`` that takes no positional arguments
(its state snapshot is captured at evaluation time from the framework's own
caches) and returns ``bool``.  They are cheap to construct and re-evaluate —
every ``__call__`` reads the live cache, so changing entity state between
listener registrations is reflected without restarting the app.

API sketch::

    from domovoy.plugins.callbacks.conditions import (
        StateIs, NumericState, TimeBetween, SunIs, AnyOf, AllOf, Not, Predicate,
    )

    self.callbacks.listen_state(
        motion, self.lights_on, to="on",
        when=[
            StateIs(lambda self: self.hass.entities.person.carlos, "home"),
            TimeBetween("21:00", "06:30"),
        ],
    )

    # Imperative check via self.conditions.check(...)
    if await self.conditions.check(SunIs("below_horizon")):
        ...

    # Schedule guard
    self.callbacks.run_every(Interval(minutes=5), self.poll, when=StateIs(plug, "on"))

Design notes:

- ``when=`` accepts a single condition or a list of conditions.  A list is
  treated as implicit ``AllOf``.
- Conditions are evaluated *after* all other pipeline stages (``to=``/``from_=``
  filter, ``for_=`` stable-state hold, ``debounce=``/``throttle=``/``cooldown=``
  rate control).  A rate-limited callback that then fails its guard **consumes no
  rate budget** — the guard runs last in the pipeline, inside ``_invoke_matched``
  before the actual user callback, so a suppressed invocation is recorded as
  ``SKIPPED_FILTERED`` and does not increment ``times_called``.

  Guard ordering in the pipeline:
    1. ``to=``/``from_=`` filter    → SKIP if fails
    2. ``for_=`` stable-state hold  → DEFER until stable
    3. ``debounce=``/``throttle=``  → SKIP (rate-suppressed)
    4. ``when=`` guard (this file)  → SKIP_FILTERED if predicate returns False
    5. callback invocation          → OK

  Consequence: a throttle/cooldown window is opened by the leading-edge
  transition *before* the guard is checked (stages 3→4 ordering).  This matches
  the intuitive model — the rate limiter counts "fires that reached me", and the
  guard says "but don't actually invoke the user code".  If you want the rate
  budget to count only guarded-through firings, place the guard logic inside the
  callback itself.  This ordering is consistent with AppDaemon's
  ``constrain_*`` kwargs which also run after rate controls.

- ``HassPlugin`` is injected into conditions that need state access (``StateIs``,
  ``NumericState``, ``SunIs``).  Binding happens in
  ``ConditionsPlugin.check()`` / the listener wrapper's guard evaluator.
  Conditions that receive a callable entity (lambda) resolve it at
  evaluation time, not at construction time, so they work before
  ``initialize()`` completes.

- ``TimeBetween`` uses the engine's configured timezone (via
  ``get_main_config().timezone``) so wall-clock comparisons survive DST.
"""

from __future__ import annotations

import datetime
import inspect
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from domovoy.core.configuration import get_main_config
from domovoy.core.logging import get_logger

if TYPE_CHECKING:
    from domovoy.plugins.hass import HassPlugin
    from domovoy.plugins.hass.entity_id import EntityID

_logcore = get_logger(__name__)

# ---------------------------------------------------------------------------
# Core protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class Condition(Protocol):
    """Protocol for a condition guard: a callable returning ``bool`` (sync or async).

    All built-in condition types implement this protocol.  User-supplied
    ``Predicate`` wrappers also conform.  A list of conditions is coerced to
    ``AllOf`` by the framework before evaluation.
    """

    def __call__(self) -> bool | Any:  # noqa: ANN401
        ...


# Public alias used in type annotations throughout the module.
AnyCondition = Condition | Callable[[], bool | Any]

# ---------------------------------------------------------------------------
# Type alias for the ``when=`` parameter accepted by listeners / schedulers.
# ---------------------------------------------------------------------------

WhenSpec = AnyCondition | Sequence[AnyCondition] | None


def _normalize_when(when: WhenSpec) -> Condition | None:
    """Coerce ``when=`` to a single ``Condition`` or ``None``.

    - ``None``           → ``None`` (no guard; fast-path in callers)
    - single condition   → returned as-is
    - list of conditions → wrapped in ``AllOf``
    """
    if when is None:
        return None
    if isinstance(when, Sequence) and not callable(when):
        items = list(when)
        if not items:
            return None
        if len(items) == 1:
            return _wrap_callable(items[0])
        return AllOf(*[_wrap_callable(c) for c in items])
    return _wrap_callable(when)


def _wrap_callable(cond: AnyCondition) -> Condition:
    """Ensure *cond* satisfies the Condition protocol."""
    if isinstance(cond, Condition):
        return cond
    # A plain callable (lambda, function): wrap in Predicate.
    return Predicate(cond)


async def evaluate_condition(cond: Condition, *, hass: HassPlugin | None = None) -> bool:
    """Evaluate *cond*, injecting *hass* if it is a ``HassCondition`` (or composite).

    Handles both synchronous and asynchronous conditions.  Always returns a
    plain ``bool`` — truthy non-bool returns from ``Predicate`` are coerced.

    Injection uses a duck-type ``hasattr`` check so composite conditions
    (``AllOf``, ``AnyOf``, ``Not``) — which define ``_inject_hass`` without
    inheriting from ``HassCondition`` — also receive the plugin.
    """
    if hass is not None and hasattr(cond, "_inject_hass"):
        cond._inject_hass(hass)  # type: ignore[attr-defined]  # noqa: SLF001

    result = cond()
    if inspect.isawaitable(result):
        result = await result
    return bool(result)


# ---------------------------------------------------------------------------
# Base classes
# ---------------------------------------------------------------------------


class HassCondition:
    """Mixin for conditions that need access to the HassPlugin state cache.

    Callers (``ConditionsPlugin``, listener wrapper) inject ``hass`` via
    ``_inject_hass`` before evaluating.  Conditions that do not inherit from
    this class need no injection.
    """

    _hass: HassPlugin | None = None

    def _inject_hass(self, hass: HassPlugin) -> None:
        self._hass = hass

    def _require_hass(self) -> HassPlugin:
        if self._hass is None:
            msg = (
                f"{type(self).__name__} requires Home Assistant to be configured. "
                "Make sure hass_url and hass_access_token are set in config.yml."
            )
            raise RuntimeError(msg)
        return self._hass


# ---------------------------------------------------------------------------
# Built-in condition types
# ---------------------------------------------------------------------------


class StateIs(HassCondition):
    """True when an entity's current state matches one of the given values.

    Args:
        entity_id: An ``EntityID`` or a zero-argument callable (e.g.
            ``lambda: self.config.plug``) that returns one.  The callable form
            is useful in declarative decorators where ``self`` is not yet
            available at class-definition time.
        *states: One or more values to match against.  Compared with ``==``
            against the raw state string returned by the state cache.

    Example::

        StateIs(person_carlos, "home")
        StateIs(switch_plug, "on", "unavailable")
        StateIs(lambda: self.config.plug, "on")

    """

    def __init__(self, entity_id: EntityID | Callable[[], EntityID], *states: object) -> None:
        if not states:
            msg = "StateIs requires at least one state value to match"
            raise ValueError(msg)
        self._entity_id = entity_id
        self._states = states

    def __call__(self) -> bool:
        hass = self._require_hass()
        eid = self._entity_id() if callable(self._entity_id) else self._entity_id
        try:
            raw = hass.get_state_raw(eid)
        except Exception:
            return False
        return raw in self._states

    def __repr__(self) -> str:
        return f"StateIs({self._entity_id!r}, {', '.join(repr(s) for s in self._states)})"


class NumericState(HassCondition):
    """True when an entity's numeric state satisfies ``above`` and/or ``below``.

    At least one of ``above`` or ``below`` must be supplied.  If both are given,
    both constraints must be satisfied (i.e. value is in the half-open interval
    ``(above, below)``).  The state is parsed to ``float``; if parsing fails the
    condition returns ``False`` rather than raising.

    Args:
        entity_id: An ``EntityID`` or zero-argument callable returning one.
        above: Lower exclusive bound.  Pass ``None`` for no lower constraint.
        below: Upper exclusive bound.  Pass ``None`` for no upper constraint.

    Example::

        NumericState(sensor_temp, above=20.0, below=25.0)  # 20 < value < 25
        NumericState(sensor_temp, below=0)                 # below freezing

    """

    def __init__(
        self,
        entity_id: EntityID | Callable[[], EntityID],
        *,
        above: float | None = None,
        below: float | None = None,
    ) -> None:
        if above is None and below is None:
            msg = "NumericState requires at least one of above= or below="
            raise ValueError(msg)
        self._entity_id = entity_id
        self._above = above
        self._below = below

    def __call__(self) -> bool:
        from domovoy.plugins.hass.exceptions import HassUnknownEntityError  # noqa: PLC0415

        hass = self._require_hass()
        eid = self._entity_id() if callable(self._entity_id) else self._entity_id
        try:
            raw = hass.get_state_raw(eid)
            value = float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError, HassUnknownEntityError):
            # Swallow only the expected "can't evaluate" cases: a missing entity
            # or a non-numeric/None state. Any other error (bad EntityID type,
            # plugin misconfig) should surface, not be hidden behind a False guard.
            return False
        if self._above is not None and value <= self._above:
            return False
        if self._below is not None and value >= self._below:  # noqa: SIM103
            return False
        return True

    def __repr__(self) -> str:
        parts = [repr(self._entity_id)]
        if self._above is not None:
            parts.append(f"above={self._above!r}")
        if self._below is not None:
            parts.append(f"below={self._below!r}")
        return f"NumericState({', '.join(parts)})"


def _get_config_tz() -> ZoneInfo:
    return ZoneInfo(get_main_config().timezone)


def _parse_time(t: str | datetime.time) -> datetime.time:
    """Parse a ``"HH:MM"`` or ``"HH:MM:SS"`` string to ``datetime.time``."""
    if isinstance(t, datetime.time):
        return t
    parts = t.split(":")
    if len(parts) == 2:
        return datetime.time(int(parts[0]), int(parts[1]))
    if len(parts) == 3:
        return datetime.time(int(parts[0]), int(parts[1]), int(parts[2]))
    msg = f"Cannot parse time string {t!r}; expected HH:MM or HH:MM:SS"
    raise ValueError(msg)


class TimeBetween:
    """True when the current wall-clock time is within a half-open window.

    The window is inclusive on *start* and exclusive on *end*.  If *start* is
    later than *end* the window wraps midnight, so ``TimeBetween("22:00", "06:00")``
    is active from 22:00 until 06:00 the next day.

    Uses the engine's configured timezone (``config.timezone``) for the
    current-time lookup, so DST is handled correctly.

    Args:
        start: Start of window.  Accepts ``"HH:MM"``, ``"HH:MM:SS"``, or a
            ``datetime.time`` object.
        end: End of window (exclusive).  Same formats as *start*.

    Example::

        TimeBetween("22:00", "06:00")   # wraps midnight (night)
        TimeBetween("08:00", "20:00")   # daytime only

    """

    def __init__(self, start: str | datetime.time, end: str | datetime.time) -> None:
        self._start = _parse_time(start)
        self._end = _parse_time(end)

    def __call__(self) -> bool:
        now = datetime.datetime.now(tz=_get_config_tz()).time().replace(tzinfo=None)
        start = self._start.replace(tzinfo=None)
        end = self._end.replace(tzinfo=None)
        if start <= end:
            # Normal (non-wrapping) window: 08:00 - 20:00
            return start <= now < end
        # Wrapping window: 22:00 - 06:00 (crosses midnight)
        return now >= start or now < end

    def __repr__(self) -> str:
        return f"TimeBetween({self._start!r}, {self._end!r})"


class SunIs(HassCondition):
    """True when the sun's current HA state matches the expected value.

    HA exposes the sun as ``sun.sun`` with states ``"above_horizon"`` and
    ``"below_horizon"``.  This condition reads that entity directly from the
    state cache.

    Args:
        state: The expected sun state string.  Typically one of
            ``"above_horizon"`` or ``"below_horizon"``.

    Example::

        SunIs("below_horizon")   # after sunset
        SunIs("above_horizon")   # during daylight

    """

    _SUN_ENTITY = "sun.sun"

    def __init__(self, state: str) -> None:
        self._state = state

    def __call__(self) -> bool:
        hass = self._require_hass()
        # Import here to avoid circular imports at module level.
        from domovoy.plugins.hass.domains import get_type_instance_for_entity_id  # noqa: PLC0415

        try:
            eid = get_type_instance_for_entity_id(self._SUN_ENTITY)
            raw = hass.get_state_raw(eid)
        except Exception:
            return False
        return raw == self._state

    def __repr__(self) -> str:
        return f"SunIs({self._state!r})"


# ---------------------------------------------------------------------------
# Boolean combinators
# ---------------------------------------------------------------------------


class AllOf:
    """True when ALL of the given conditions are true (logical AND).

    Short-circuits on the first ``False``.  Supports both sync and async
    conditions (async evaluation requires the caller to ``await`` the
    ``__call__`` result; the ``evaluate_condition`` helper does this).

    Example::

        AllOf(StateIs(person, "home"), TimeBetween("22:00", "06:00"))
    """

    def __init__(self, *conditions: AnyCondition) -> None:
        self._conditions = [_wrap_callable(c) for c in conditions]

    async def __call__(self) -> bool:
        # HassCondition injection is handled by evaluate_condition above; pass
        # _hass through if we have it (populated by _inject_hass on AllOf itself).
        hass = getattr(self, "_hass", None)
        for cond in self._conditions:
            if isinstance(cond, HassCondition) and hass is not None:
                cond._inject_hass(hass)  # noqa: SLF001
            result = cond()
            if inspect.isawaitable(result):
                result = await result
            if not result:
                return False
        return True

    def _inject_hass(self, hass: HassPlugin) -> None:  # type: ignore[override]
        # Propagate injection into all sub-conditions.
        self._hass = hass  # type: ignore[assignment]
        for cond in self._conditions:
            if isinstance(cond, HassCondition):
                cond._inject_hass(hass)  # noqa: SLF001

    def __repr__(self) -> str:
        return f"AllOf({', '.join(repr(c) for c in self._conditions)})"


class AnyOf:
    """True when ANY of the given conditions is true (logical OR).

    Short-circuits on the first ``True``.

    Example::

        AnyOf(StateIs(person_a, "home"), StateIs(person_b, "home"))
    """

    def __init__(self, *conditions: AnyCondition) -> None:
        self._conditions = [_wrap_callable(c) for c in conditions]

    async def __call__(self) -> bool:
        hass = getattr(self, "_hass", None)
        for cond in self._conditions:
            if isinstance(cond, HassCondition) and hass is not None:
                cond._inject_hass(hass)  # noqa: SLF001
            result = cond()
            if inspect.isawaitable(result):
                result = await result
            if result:
                return True
        return False

    def _inject_hass(self, hass: HassPlugin) -> None:  # type: ignore[override]
        self._hass = hass  # type: ignore[assignment]
        for cond in self._conditions:
            if isinstance(cond, HassCondition):
                cond._inject_hass(hass)  # noqa: SLF001

    def __repr__(self) -> str:
        return f"AnyOf({', '.join(repr(c) for c in self._conditions)})"


class Not:
    """Negates a condition: true when the wrapped condition is false.

    Example::

        Not(StateIs(person, "home"))   # nobody home
        Not(TimeBetween("00:00", "08:00"))  # not between midnight and 8 AM
    """

    def __init__(self, condition: AnyCondition) -> None:
        self._condition = _wrap_callable(condition)

    async def __call__(self) -> bool:
        hass = getattr(self, "_hass", None)
        cond = self._condition
        if isinstance(cond, HassCondition) and hass is not None:
            cond._inject_hass(hass)  # noqa: SLF001
        result = cond()
        if inspect.isawaitable(result):
            result = await result
        return not result

    def _inject_hass(self, hass: HassPlugin) -> None:  # type: ignore[override]
        self._hass = hass  # type: ignore[assignment]
        if isinstance(self._condition, HassCondition):
            self._condition._inject_hass(hass)  # noqa: SLF001

    def __repr__(self) -> str:
        return f"Not({self._condition!r})"


class Predicate:
    """Wraps an arbitrary callable as a condition (sync or async).

    Args:
        func: A zero-argument callable returning a truthy/falsy value.
            May also be an async function (coroutine).

    Example::

        Predicate(lambda: my_flag is True)
        Predicate(my_async_check)   # async def my_async_check() -> bool

    """

    def __init__(self, func: Callable[[], Any]) -> None:
        self._func = func

    def __call__(self) -> Any:  # noqa: ANN401
        return self._func()

    def __repr__(self) -> str:
        name = getattr(self._func, "__name__", repr(self._func))
        return f"Predicate({name!r})"


# ---------------------------------------------------------------------------
# Guard evaluation helper used by listener wrapper + scheduler wrapper
# ---------------------------------------------------------------------------


async def evaluate_when(
    when: Condition | None,
    *,
    hass: HassPlugin | None,
) -> bool:
    """Evaluate the ``when=`` guard, injecting *hass* for state-based conditions.

    Returns ``True`` if there is no guard or if the guard passes.  Returns
    ``False`` if the guard explicitly returns a falsy value.

    This is called inside ``_invoke_matched`` (listener pipeline) and inside
    the scheduler wrapper (scheduler pipeline) — both places that have already
    passed all prior stages.
    """
    if when is None:
        return True
    return await evaluate_condition(when, hass=hass)


__all__ = [
    "AllOf",
    "AnyCondition",
    "AnyOf",
    "Condition",
    "HassCondition",
    "Not",
    "NumericState",
    "Predicate",
    "StateIs",
    "SunIs",
    "TimeBetween",
    "WhenSpec",
    "_normalize_when",
    "evaluate_condition",
    "evaluate_when",
]
