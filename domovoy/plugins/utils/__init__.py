from __future__ import annotations

import asyncio
import datetime
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import TYPE_CHECKING, ParamSpec, TypeVar
from warnings import deprecated

import pytz
from dateutil.parser import parse

from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppWrapper
from domovoy.core.configuration import get_main_config
from domovoy.core.utils import as_float, as_int, get_callback_name
from domovoy.plugins.plugins import AppPlugin

if TYPE_CHECKING:
    from domovoy.plugins.callbacks import CallbacksPlugin
    from domovoy.plugins.callbacks.state_machine import StateMachine

TFloat = TypeVar("TFloat", bound=float | None)
TInt = TypeVar("TInt", bound=float | None)

P = ParamSpec("P")
T = TypeVar("T")


class UtilsPlugin(AppPlugin):
    def __init__(self, name: str, wrapper: AppWrapper) -> None:
        super().__init__(name, wrapper)

    def parse_float(self, val: object, default: TFloat = None) -> float | TFloat:
        return as_float(val, default)  # type: ignore

    def parse_int(self, val: object, default: TInt = None) -> int | TInt:
        return as_int(val, default)  # type: ignore

    def parse_int_or_float(self, val: object) -> int | float | None:
        # Check if the value is already a float *before* trying int(),
        # because int(3.9) silently truncates to 3 -- the float branch would
        # then be unreachable for actual float inputs.
        if isinstance(val, float):
            return val
        int_result = self.parse_int(val)
        if int_result is not None:
            return int_result

        float_result = self.parse_float(val)
        if float_result is not None:
            return float_result

        return None

    def run_async(
        self,
        callback: Callable[P, Awaitable[T]],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> asyncio.Task[T]:
        # Use get_running_loop() (correct inside async context) instead
        # of the deprecated get_event_loop().  Keep a strong reference to the
        # task in the running-tasks set so the GC cannot collect it mid-flight.
        from domovoy.core.task_utils import _running_tasks  # noqa: PLC0415

        async def callback_wrapper() -> T:
            return await callback(*args, **kwargs)

        task: asyncio.Task[T] = asyncio.get_running_loop().create_task(
            callback_wrapper(),
            name=get_callback_name(callback),
        )
        # Hold a strong reference so the task survives until completion.
        _running_tasks.add(task)  # type: ignore[arg-type]
        task.add_done_callback(_running_tasks.discard)  # type: ignore[arg-type]
        return task

    def run_in_executor(
        self,
        callback: Callable[P, T],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> asyncio.Future[T]:
        def callback_wrapper() -> T:
            return callback(*args, **kwargs)

        # Use get_running_loop() instead of deprecated get_event_loop().
        return asyncio.get_running_loop().run_in_executor(None, callback_wrapper)

    @deprecated("use time plugin")
    async def sleep_for(self, interval: Interval) -> None:
        await asyncio.sleep(interval.total_seconds())

    @deprecated("use time plugin")
    def parse_date(self, string: str) -> datetime.datetime:
        return parse(string)

    async def state_machine[TState: Enum](
        self,
        state_type: type[TState],
        *,
        initial: TState,
        transitions: dict[TState, list[TState]],
        mirror_to_servent: str | None = None,
    ) -> StateMachine[TState]:
        """Create a :class:`~domovoy.plugins.callbacks.state_machine.StateMachine`.

        Convenience alias for ``self.callbacks.state_machine(...)``.  Both paths
        produce an identical result; use whichever reads more naturally in your
        app.

        Timers are owned by the app's callbacks plugin and are cancelled
        automatically on termination or reload.  See
        :meth:`~domovoy.plugins.callbacks.CallbacksPlugin.state_machine` for
        full parameter documentation.
        """
        callbacks: CallbacksPlugin = self._wrapper.get_pluginx(
            # Import is deferred to avoid a circular import between utils and callbacks.
            __import__("domovoy.plugins.callbacks", fromlist=["CallbacksPlugin"]).CallbacksPlugin,
        )
        return await callbacks.state_machine(
            state_type,
            initial=initial,
            transitions=transitions,
            mirror_to_servent=mirror_to_servent,
        )

    @deprecated("use time plugin")
    def timedelta_from_now(
        self,
        date: datetime.datetime | str,
        target_tz: pytz.BaseTzInfo | None = None,
    ) -> datetime.timedelta:
        if target_tz is None:
            target_tz = get_main_config().get_timezone()

        date = date if isinstance(date, datetime.datetime) else parse(date)

        has_tz_info = date.tzinfo is not None and date.tzinfo.utcoffset(date) is not None

        if not has_tz_info:
            if target_tz is None:
                raise ValueError(
                    "Date provided does not have timezone and a target timezone was not provided",
                )
            date = target_tz.localize(date)

        now = datetime.datetime.now(target_tz)

        return now - date
