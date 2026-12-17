"""State machine helper.

Provides :class:`StateMachine`, a reusable FSM that handles transition
validation, entry/exit hooks, per-state timeouts via :class:`TimerHandle`,
optional ServEnt sensor mirroring, and automatic cleanup on
app termination.

Typical usage inside an app's ``initialize()``::

    from enum import auto, Enum

    class Mode(Enum):
        IDLE = auto()
        WARMING_UP = auto()
        RUNNING = auto()
        ERROR = auto()

    async def initialize(self) -> None:
        self.machine = await self.callbacks.state_machine(
            Mode,
            initial=Mode.IDLE,
            transitions={
                Mode.IDLE:       [Mode.WARMING_UP],
                Mode.WARMING_UP: [Mode.RUNNING, Mode.ERROR],
                Mode.RUNNING:    [Mode.IDLE, Mode.ERROR],
                Mode.ERROR:      [Mode.IDLE],
            },
            mirror_to_servent="system_state",
        )
        self.machine.on_enter(Mode.WARMING_UP, self._start_warmup)
        self.machine.on_exit(Mode.WARMING_UP, self._stop_warmup)
        self.machine.after(Mode.WARMING_UP, Interval(minutes=5), goto=Mode.RUNNING)

        await self.machine.transition_to(Mode.WARMING_UP)

Timers are owned by the callbacks plugin so they are cancelled automatically
when the app terminates or reloads.  There is no manual cleanup needed.

Invalid transitions raise :class:`~domovoy.core.errors.DomovoyStateMachineError`.
Concurrent calls to :meth:`~StateMachine.transition_to` are serialised by an
``asyncio.Lock``; a transition already in progress is waited on before the next
one begins.
"""

from __future__ import annotations

import asyncio
import datetime
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import TYPE_CHECKING, Any, TypeVar

from domovoy.applications.types import Interval, to_interval
from domovoy.core.errors import DomovoyStateMachineError

if TYPE_CHECKING:
    from domovoy.plugins.callbacks import CallbacksPlugin
    from domovoy.plugins.callbacks.timer_handle import TimerHandle
    from domovoy.plugins.servents.entities import ServEntSensor

TState = TypeVar("TState", bound=Enum)

# Hook type: an async or sync callable that accepts no arguments.
Hook = Callable[[], None | Awaitable[None]]


class StateMachine[TState: Enum]:
    """A validated finite state machine with entry/exit hooks and timed auto-transitions.

    Create instances through
    :meth:`~domovoy.plugins.callbacks.CallbacksPlugin.state_machine` so that
    timer resources are properly tracked.

    Args:
        callbacks: The owning app's callbacks plugin (used to create timers).
        state_type: The ``Enum`` class whose members are the valid states.
        initial: The state the machine starts in.
        transitions: Mapping of ``state -> [allowed_target_states]``.  A state
            absent from the mapping cannot be departed from.  An empty list means
            the state is a terminal sink.
        mirror_sensor: A pre-created :class:`~domovoy.plugins.servents.entities.ServEntSensor`
            to update on every state change.  Pass ``None`` to disable mirroring.
            See ``mirror_to_servent`` in
            :meth:`~domovoy.plugins.callbacks.CallbacksPlugin.state_machine`
            for auto-creation.

    """

    def __init__(
        self,
        callbacks: CallbacksPlugin,
        state_type: type[TState],
        initial: TState,
        transitions: dict[TState, list[TState]],
        mirror_sensor: ServEntSensor | None = None,
    ) -> None:
        self._callbacks = callbacks
        self._state_type = state_type
        self._current: TState = initial
        self._transitions: dict[TState, list[TState]] = transitions

        # Hook storage: state -> list of callables.
        self._on_enter: dict[TState, list[Hook]] = {}
        self._on_exit: dict[TState, list[Hook]] = {}

        # Per-state timeout configuration: state -> (interval_spec, goto_state).
        # Only one timeout timer is active at a time (cancelled on state exit).
        self._timeout_timer: TimerHandle[Any] | None = None
        self._timeout_cfg: dict[TState, tuple[Interval | datetime.timedelta | str, TState]] = {}

        # Serialise concurrent transition_to() calls.
        self._lock = asyncio.Lock()

        # Optional ServEnt sensor to mirror the current state name.
        self._mirror_sensor: ServEntSensor | None = mirror_sensor

    # ------------------------------------------------------------------
    # Public - inspection
    # ------------------------------------------------------------------

    @property
    def state(self) -> TState:
        """The current state of the machine."""
        return self._current

    @property
    def current(self) -> TState:
        """Alias for :attr:`state`."""
        return self._current

    # ------------------------------------------------------------------
    # Public - hook registration
    # ------------------------------------------------------------------

    def on_enter(self, state: TState, callback: Hook) -> None:
        """Register *callback* to run when *state* is entered.

        Multiple callbacks per state are supported and are called in
        registration order.
        """
        self._on_enter.setdefault(state, []).append(callback)

    def on_exit(self, state: TState, callback: Hook) -> None:
        """Register *callback* to run when *state* is exited.

        Called before the machine's current state is updated.
        """
        self._on_exit.setdefault(state, []).append(callback)

    def after(
        self,
        state: TState,
        interval: Interval | datetime.timedelta | str,
        *,
        goto: TState,
    ) -> None:
        """Auto-transition to *goto* after *interval* of being in *state*.

        The timer is armed each time *state* is entered and cancelled each time
        it is exited.  Reentrance (transitioning from a state back to itself) is
        not allowed by the transition guard, so the timer is stable while the
        machine is in *state*.

        If *state* has already been entered before :meth:`after` is called, the
        timeout is NOT retroactively applied.  Register all timeouts before the
        first call to :meth:`transition_to`.

        Calling :meth:`after` twice for the same state replaces the previous
        timeout configuration.

        Args:
            state: The state the timeout applies to.
            interval: Duration after which the auto-transition fires.
            goto: Target state for the auto-transition.

        """
        self._timeout_cfg[state] = (interval, goto)

    # ------------------------------------------------------------------
    # Public - transitions
    # ------------------------------------------------------------------

    async def transition_to(self, new_state: TState) -> None:
        """Transition to *new_state*.

        Validates the transition against the declared map, runs exit hooks for
        the current state, updates the current state, cancels any active timeout
        timer, arms a new timeout timer if configured for the new state, runs
        entry hooks, and updates the mirrored ServEnt sensor (if any).

        Raises:
            DomovoyStateMachineError: If the transition from the current state to
                *new_state* is not declared in the ``transitions`` map, or if
                *new_state* equals the current state (self-transition).

        """
        async with self._lock:
            await self._do_transition(new_state)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    async def _do_transition(self, new_state: TState) -> None:
        old_state = self._current

        if old_state == new_state:
            msg = (
                f"Self-transition is not allowed: {new_state!r} -> {new_state!r}."
                " Model re-entry as a separate idle/reset state."
            )
            raise DomovoyStateMachineError(msg)

        allowed = self._transitions.get(old_state)
        if allowed is None:
            msg = f"No transitions are declared for state {old_state!r}. Cannot transition to {new_state!r}."
            raise DomovoyStateMachineError(msg)
        if new_state not in allowed:
            allowed_names = ", ".join(repr(s) for s in allowed)
            msg = (
                f"Invalid transition: {old_state!r} -> {new_state!r}."
                f" Allowed targets from {old_state!r}: [{allowed_names}]."
            )
            raise DomovoyStateMachineError(msg)

        # --- exit phase ---
        await self._run_hooks(self._on_exit.get(old_state, []))
        self._cancel_timeout()

        # --- commit ---
        self._current = new_state

        # --- arm new timeout BEFORE entry hooks so the timer starts from
        #     the moment we enter the state, not after the hooks complete ---
        self._arm_timeout(new_state)

        # --- entry phase ---
        await self._run_hooks(self._on_enter.get(new_state, []))

        # --- mirror ---
        if self._mirror_sensor is not None:
            await self._mirror_sensor.set_to(new_state.name.lower())

    async def _run_hooks(self, hooks: list[Hook]) -> None:
        for hook in hooks:
            result = hook()
            if asyncio.iscoroutine(result):
                await result

    def _cancel_timeout(self) -> None:
        if self._timeout_timer is not None:
            self._timeout_timer.cancel()
            self._timeout_timer = None

    def _arm_timeout(self, state: TState) -> None:
        if state not in self._timeout_cfg:
            return

        interval_spec, goto = self._timeout_cfg[state]
        interval = to_interval(interval_spec)

        # Capture state in closure so that if the machine moves on before
        # the timer fires, the guard in _auto_transition prevents stale transitions.
        captured_state = state

        async def _auto_transition() -> None:
            # Guard: if the machine has already left this state (e.g., the timer
            # was supposed to be cancelled but the race window was hit), do nothing.
            if self._current is not captured_state:
                return
            await self.transition_to(goto)

        self._timeout_timer = self._callbacks.timer(interval, _auto_transition)  # type: ignore[assignment]
