import asyncio
import logging
from asyncio import Task
from collections.abc import Coroutine
from typing import Any

_logger = logging.getLogger(__name__)

_running_tasks: set[Task[Any]] = set()


def _log_task_exception(task: Task[Any]) -> None:
    """Done-callback that logs any exception raised by a fire-and-forget task."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        _logger.error(
            "Unhandled exception in background task %r: %s",
            task.get_name(),
            exc,
            exc_info=exc,
        )


def run_and_forget_task(
    call: Coroutine[Any, Any, Any],
    name: str | None = None,
) -> Task[Any]:
    # Use get_running_loop() (correct inside the event loop) instead of
    # the deprecated get_event_loop().
    task = asyncio.get_running_loop().create_task(call, name=name)
    _running_tasks.add(task)
    task.add_done_callback(_running_tasks.discard)
    task.add_done_callback(_log_task_exception)
    return task


def cancel_all_pending_tasks() -> None:
    for t in _running_tasks:
        t.cancel()
