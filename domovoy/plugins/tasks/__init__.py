"""App-scoped background tasks with lifecycle cleanup.

Provides ``self.tasks`` on every :class:`~domovoy.applications.AppBase` instance.

Two capabilities are exposed:

1. **Owned tasks** — ``self.tasks.create(coro, name=)`` spawns an asyncio
   task that is automatically cancelled when the app terminates or hot-reloads.
   Exceptions are logged through the app's own logger and do **not** crash the
   app. Returns a :class:`TaskHandle` with ``cancel()`` and ``done`` properties
   for optional manual control.

2. **Isolated gather** — ``await self.tasks.gather_isolated(*coros)`` runs
   coroutines concurrently.  A failure in one logs the exception through the
   app logger and returns it as a value; it does **not** cancel the siblings.
   Returns a ``list[T | BaseException]`` in the same order as the input.

Non-duplication note
--------------------
Spec-05 already gave ``utils.run_async`` strong-reference tracking so GC
cannot collect tasks mid-flight.  This module builds on that foundation:
``create()`` registers tasks in the *per-app* registry so they are cancelled
on teardown, whereas ``utils.run_async`` only registers in the global set and
is now deprecated in favour of ``self.tasks.create()``.

Example usage::

    class PollingApp(AppBase[MyConfig]):
        async def initialize(self) -> None:
            # Long-running loop — auto-cancelled on reload/terminate
            self.tasks.create(self._poll_loop(), name="poll_loop")

            # Concurrent zone updates — isolated failure, all siblings complete
            results = await self.tasks.gather_isolated(
                *(self._update_zone(z) for z in self.config.zones)
            )
            for r in results:
                if isinstance(r, BaseException):
                    self.log.error("Zone update failed: {err}", err=r)

        async def _poll_loop(self) -> None:
            while True:
                await self._fetch_data()
                await asyncio.sleep(30)
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from domovoy.core.logging import get_logger
from domovoy.plugins.plugins import AppPlugin

if TYPE_CHECKING:
    from domovoy.core.app_infra import AppWrapper

_logcore = get_logger(__name__)

T = TypeVar("T")


@dataclass
class TaskHandle:
    """A handle to an app-owned background task.

    Returned by :meth:`TasksPlugin.create`.  Provides ``cancel()`` for early
    cancellation and ``done`` to poll completion without blocking.
    """

    _task: asyncio.Task[Any]

    def cancel(self) -> bool:
        """Request cancellation of the underlying task.

        Returns ``True`` if the task was successfully requested to cancel,
        ``False`` if it was already done.  Mirrors :meth:`asyncio.Task.cancel`.
        """
        return self._task.cancel()

    @property
    def done(self) -> bool:
        """``True`` if the task has completed (successfully, with an exception, or cancelled)."""
        return self._task.done()

    @property
    def name(self) -> str:
        """The asyncio task name (set via the ``name=`` argument to :meth:`TasksPlugin.create`)."""
        return self._task.get_name()


class TasksPlugin(AppPlugin):
    """Plugin that provides app-scoped background tasks and isolated gather.

    Injected as ``self.tasks`` on every :class:`~domovoy.applications.AppBase`
    instance.  All tasks created through this plugin are automatically cancelled
    when the app terminates or hot-reloads.

    See :doc:`/guides/background-tasks` for usage examples.
    """

    # Registry of owned tasks.  Strong references prevent GC collection mid-flight
    # (the same technique used by task_utils._running_tasks at the engine level).
    # The set is iterated on teardown to cancel everything.
    _owned_tasks: set[asyncio.Task[Any]]

    def __init__(self, name: str, wrapper: AppWrapper) -> None:
        super().__init__(name, wrapper)
        self._owned_tasks = set()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create(
        self,
        coro: Coroutine[Any, Any, T],
        *,
        name: str | None = None,
    ) -> TaskHandle:
        """Spawn *coro* as a background task owned by this app.

        The task is cancelled automatically when the app terminates or is
        hot-reloaded.  Exceptions (other than :exc:`asyncio.CancelledError`)
        are logged through the app's logger at ERROR level and do **not** crash
        the app or propagate to the caller.

        Args:
            coro: An unawaited coroutine to run in the background.
            name: Optional asyncio task name shown in debug output.  Defaults to
                ``"tasks.<app_name>.<counter>"``.

        Returns:
            A :class:`TaskHandle` with ``cancel()`` and ``done`` for optional
            manual control.

        Example::

            handle = self.tasks.create(self._poll_loop(), name="poll_loop")
            # Later, if needed:
            handle.cancel()

        """
        task_name = name if name is not None else f"tasks.{self._wrapper.app_name}"

        task: asyncio.Task[T] = asyncio.get_running_loop().create_task(coro, name=task_name)

        # Hold a strong reference so GC cannot collect mid-flight.
        self._owned_tasks.add(task)

        # Attach done-callbacks: remove from registry when done, and log exceptions.
        task.add_done_callback(self._owned_tasks.discard)
        task.add_done_callback(self._make_exception_logger(task_name))

        _logcore.trace(
            "App {app_name} created background task {task_name!r}",
            app_name=self._wrapper.app_name,
            task_name=task_name,
        )

        return TaskHandle(_task=task)

    async def gather_isolated(
        self,
        *coros: Coroutine[Any, Any, T],
    ) -> list[T | BaseException]:
        """Run *coros* concurrently without letting one failure cancel the others.

        Each coroutine is awaited independently.  If a coroutine raises, the
        exception is:

        - logged through the app's logger at ERROR level,
        - included in the result list at the corresponding index as the
          :class:`BaseException` instance.

        Siblings are **not** cancelled on failure — all coroutines run to
        completion (or their own failure).  :exc:`asyncio.CancelledError` is
        treated the same as any other exception (logged, included as a value)
        so that external cancellation of the calling task is not silently
        swallowed; re-raising is intentionally avoided because siblings would
        then be abandoned.

        Args:
            *coros: Unawaited coroutines to run concurrently.

        Returns:
            A ``list`` in the same order as *coros*.  Each element is either the
            coroutine's return value or the :class:`BaseException` it raised.

        Example::

            results = await self.tasks.gather_isolated(
                self._update_zone("kitchen"),
                self._update_zone("bedroom"),
            )
            for r in results:
                if isinstance(r, BaseException):
                    self.log.error("Zone update failed: {err}", err=r)

        """
        if not coros:
            return []

        # asyncio.gather with return_exceptions=True returns BaseException instances
        # in-place without cancelling siblings — exactly the semantics we want.
        # We wrap each coroutine in an exception-logging shim so failures are
        # surfaced through the app logger before being returned as values.
        tasks = [asyncio.ensure_future(coro) for coro in coros]
        raw: list[T | BaseException] = await asyncio.gather(*tasks, return_exceptions=True)

        results: list[T | BaseException] = []
        for idx, item in enumerate(raw):
            if isinstance(item, BaseException):
                self._wrapper.logger.error(
                    "gather_isolated: coroutine at index {idx} raised {exc_type}: {exc}",
                    idx=idx,
                    exc_type=type(item).__name__,
                    exc=item,
                    exc_info=item,
                )
            results.append(item)

        return results

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def cancel_all(self) -> int:
        """Cancel all owned tasks.

        Called automatically by the engine during app termination/reload.
        May also be called manually from ``finalize()``.

        Returns:
            The number of tasks that were requested to cancel (tasks already
            done are not counted).

        """
        count = 0
        # Snapshot the set to avoid mutating while iterating (done-callbacks
        # discard items from _owned_tasks as tasks complete).
        for task in list(self._owned_tasks):
            if not task.done():
                task.cancel()
                count += 1

        if count:
            _logcore.debug(
                "Cancelled {count} background task(s) for app {app_name}",
                count=count,
                app_name=self._wrapper.app_name,
            )

        return count

    def task_names(self) -> list[str]:
        """Return the names of all currently live (not-done) owned tasks.

        Useful for introspection and testing.
        """
        return [t.get_name() for t in self._owned_tasks if not t.done()]

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _make_exception_logger(self, task_name: str) -> Callable[[asyncio.Task[Any]], None]:
        """Return a done-callback that logs any exception via the app's logger."""
        logger = self._wrapper.logger

        def _log_exception(task: asyncio.Task[Any]) -> None:
            if task.cancelled():
                logger.trace(
                    "Background task {task_name!r} was cancelled",
                    task_name=task_name,
                )
                return
            exc = task.exception()
            if exc is not None:
                logger.error(
                    "Unhandled exception in background task {task_name!r}: {exc}",
                    task_name=task_name,
                    exc=exc,
                    exc_info=exc,
                )

        return _log_exception
