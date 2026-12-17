from __future__ import annotations

import datetime
from typing import TYPE_CHECKING, Any

from domovoy.applications.types import Interval
from domovoy.core.errors import DomovoyTimerError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from domovoy.plugins.callbacks import CallbacksPlugin


class TimerState:
    """Lifecycle states of a :class:`TimerHandle`.

    - ``IDLE``: created but never started, or explicitly cancelled while idle.
    - ``PENDING``: armed with a scheduled job that has not yet fired.
    - ``FIRED``: the scheduled callback has been invoked; the timer is spent.
    - ``CANCELLED``: a pending job was cancelled before firing.
    """

    IDLE = "idle"
    PENDING = "pending"
    FIRED = "fired"
    CANCELLED = "cancelled"


class TimerHandle[**P]:
    """A first-class, restartable handle over a one-shot scheduled callback.

    Instead of juggling a bare ``str`` callback id and hand-rolling
    cancel-before-reschedule bookkeeping, an author holds a ``TimerHandle`` and
    calls :meth:`restart`, :meth:`cancel`, :meth:`extend`, or inspects
    :attr:`is_active` / :attr:`fires_at` / :attr:`remaining`.

    The handle is owned by the app wrapper (its underlying scheduler
    registration lives in ``app_wrapper.scheduler_callbacks``) and is
    auto-cancelled when the app terminates or reloads, exactly like every other
    callback.

    Idempotency contract:

    - :meth:`cancel` on an already-fired (or already-cancelled, or idle) timer
      is a no-op.
    - :meth:`restart` replaces any pending job with a fresh countdown; it also
      re-arms a fired/cancelled/idle timer.
    - :meth:`extend` only makes sense while the timer is pending — extending a
      fired or inactive timer raises :class:`DomovoyTimerError`.

    Time is read exclusively through the owning plugin's clock seam
    (``CallbacksPlugin._now``), never via a direct wall-clock call, so a test
    harness with a fake clock can drive timers deterministically.
    """

    __slots__ = (
        "__callback",
        "__callback_args",
        "__callback_id",
        "__callback_kwargs",
        "__fires_at",
        "__interval",
        "__plugin",
        "__state",
    )

    def __init__(
        self,
        plugin: CallbacksPlugin,
        interval: Interval,
        callback: Callable[P, None | Awaitable[None]],
        callback_args: tuple[Any, ...],
        callback_kwargs: dict[str, Any],
        *,
        start: bool = True,
    ) -> None:
        if not interval.is_valid():
            raise DomovoyTimerError(
                "Cannot create a timer with an empty or negative interval",
            )

        self.__plugin = plugin
        self.__interval = interval
        self.__callback = callback
        self.__callback_args = callback_args
        self.__callback_kwargs = callback_kwargs
        self.__callback_id: str | None = None
        self.__fires_at: datetime.datetime | None = None
        self.__state: str = TimerState.IDLE

        if start:
            self.start()

    # -- inspection ---------------------------------------------------------

    @property
    def is_active(self) -> bool:
        """``True`` while a scheduled job is pending and has not yet fired."""
        return self.__state == TimerState.PENDING

    @property
    def fires_at(self) -> datetime.datetime | None:
        """When the timer will next fire, or ``None`` if it is not pending."""
        if self.__state != TimerState.PENDING:
            return None
        return self.__fires_at

    @property
    def remaining(self) -> datetime.timedelta | None:
        """Time left before firing, or ``None`` if the timer is not pending.

        Never negative: once the fire time is in the past (the job is about to
        run or is running), this clamps to zero.
        """
        if self.__state != TimerState.PENDING or self.__fires_at is None:
            return None
        delta = self.__fires_at - self.__plugin._now()  # noqa: SLF001
        if delta < datetime.timedelta(0):
            return datetime.timedelta(0)
        return delta

    @property
    def callback_id(self) -> str | None:
        """The underlying scheduler callback id, or ``None`` if not pending.

        Exposed for interop with the existing ``str``-id based introspection
        (GraphQL/MCP). It changes on every (re)start and becomes ``None`` once
        the timer fires or is cancelled.
        """
        if self.__state != TimerState.PENDING:
            return None
        return self.__callback_id

    @property
    def interval(self) -> Interval:
        """The countdown interval this timer arms itself with."""
        return self.__interval

    @property
    def state(self) -> str:
        """The raw lifecycle state (one of :class:`TimerState`)."""
        return self.__state

    # -- control ------------------------------------------------------------

    def start(self) -> TimerHandle[P]:
        """Arm the timer with a fresh countdown.

        If a job is already pending it is replaced (equivalent to
        :meth:`restart`). Returns ``self`` for chaining.
        """
        return self.restart()

    def restart(self) -> TimerHandle[P]:
        """(Re)arm the countdown, replacing any pending job.

        Works from any state: a fired or cancelled timer becomes pending again.
        Returns ``self`` for chaining.
        """
        self.__cancel_pending_job()
        self.__arm(self.__interval.to_timedelta())
        return self

    def cancel(self) -> None:
        """Cancel a pending timer. No-op if it already fired or is inactive."""
        if self.__state != TimerState.PENDING:
            # Idempotent: cancelling a fired/idle/cancelled timer does nothing.
            return
        self.__cancel_pending_job()
        self.__state = TimerState.CANCELLED

    def extend(self, interval: Interval) -> TimerHandle[P]:
        """Push the pending fire time later by ``interval``.

        Only valid while the timer is pending. Extending a fired, cancelled, or
        never-started timer raises :class:`DomovoyTimerError` — use
        :meth:`restart` to re-arm a spent timer instead.

        Returns ``self`` for chaining.
        """
        if not interval.is_valid():
            raise DomovoyTimerError(
                "Cannot extend a timer by an empty or negative interval",
            )

        if self.__state != TimerState.PENDING or self.__fires_at is None:
            msg = (
                f"Cannot extend a timer in state {self.__state!r}; only a pending"
                " timer can be extended. Use restart() to re-arm a spent timer."
            )
            raise DomovoyTimerError(msg)

        # Anchor the extension to the current fire time so extend() composes
        # (calling it twice pushes out by the sum) rather than resetting the
        # countdown from 'now'.
        new_fires_at = self.__fires_at + interval.to_timedelta()
        self.__cancel_pending_job()
        self.__arm_at(new_fires_at)
        return self

    # -- internals ----------------------------------------------------------

    def __arm(self, delay: datetime.timedelta) -> None:
        self.__arm_at(self.__plugin._now() + delay)  # noqa: SLF001

    def __arm_at(self, fires_at: datetime.datetime) -> None:
        self.__fires_at = fires_at
        self.__state = TimerState.PENDING
        # Register the one-shot job through the plugin. The plugin hands us back
        # the callback id and invokes _on_fire when the job runs. These plugin
        # methods are a deliberate "friend" seam shared with TimerHandle.
        self.__callback_id = self.__plugin._schedule_timer_fire(  # noqa: SLF001
            self,
            fires_at,
            self.__callback,
            self.__callback_args,
            self.__callback_kwargs,
        )

    def _on_fire(self, callback_id: str) -> None:
        """Handle the plugin's post-fire notification for this timer.

        Guarded by ``callback_id`` so a stale fire from a job that ``restart``
        or ``extend`` already replaced does not clobber the new pending state.
        """
        if callback_id != self.__callback_id:
            return
        self.__state = TimerState.FIRED
        self.__fires_at = None
        self.__callback_id = None

    def __cancel_pending_job(self) -> None:
        if self.__callback_id is not None:
            self.__plugin._cancel_timer_job(self.__callback_id)  # noqa: SLF001
        self.__callback_id = None
        self.__fires_at = None

    def __repr__(self) -> str:
        return f"TimerHandle(state={self.__state!r}, interval={self.__interval!r}, fires_at={self.__fires_at!r})"
