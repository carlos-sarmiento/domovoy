"""Tests for App-scoped background tasks + isolated gather.

Coverage:
- create() returns a TaskHandle with correct .done and .name properties
- create() task runs its coroutine
- cancel() on a TaskHandle stops the task
- auto-cancel of all owned tasks on app termination (cancel_all)
- named tasks: task_names() returns live task names, excludes done tasks
- gather_isolated: all results return in order
- gather_isolated: one failure logs the error but siblings complete
- gather_isolated: exception instance returned at failing index
- gather_isolated: empty input returns empty list
- exception logging: errors in create()-owned tasks go through app's logger
- reload cleanup: tasks_plugin field on AppWrapper + cancel_all clears them
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.plugins.tasks import TaskHandle, TasksPlugin


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _build_wrapper(*, status: AppStatus = AppStatus.RUNNING) -> AppWrapper:
    """Build a minimal AppWrapper for TasksPlugin tests."""
    return AppWrapper(
        config=MagicMock(),
        app_name="test_app",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=status,
        logging_config_name="test",
        app_name_for_logs="TestApp.test_app",
    )


def _build_plugin(*, status: AppStatus = AppStatus.RUNNING) -> TasksPlugin:
    wrapper = _build_wrapper(status=status)
    return TasksPlugin("tasks", wrapper)


# ---------------------------------------------------------------------------
# TaskHandle
# ---------------------------------------------------------------------------


async def test_task_handle_done_false_while_running() -> None:
    """TaskHandle.done is False while the underlying task is still running."""
    ready = asyncio.Event()
    stop = asyncio.Event()

    async def _long() -> None:
        ready.set()
        await stop.wait()

    plugin = _build_plugin()
    handle = plugin.create(_long())
    await asyncio.wait_for(ready.wait(), timeout=1.0)

    assert not handle.done

    stop.set()
    await asyncio.wait_for(asyncio.shield(handle._task), timeout=1.0)
    assert handle.done


async def test_task_handle_done_true_after_completion() -> None:
    """TaskHandle.done is True after the coroutine finishes."""

    async def _instant() -> int:
        return 42

    plugin = _build_plugin()
    handle = plugin.create(_instant())
    await asyncio.sleep(0)  # yield to let the task run
    assert handle.done


async def test_task_handle_name() -> None:
    """TaskHandle.name returns the name passed to create()."""

    async def _noop() -> None:
        pass

    plugin = _build_plugin()
    handle = plugin.create(_noop(), name="my_custom_task")
    assert handle.name == "my_custom_task"


async def test_task_handle_cancel() -> None:
    """TaskHandle.cancel() successfully stops the task."""
    started = asyncio.Event()

    async def _forever() -> None:
        started.set()
        await asyncio.sleep(9999)

    plugin = _build_plugin()
    handle = plugin.create(_forever())
    await asyncio.wait_for(started.wait(), timeout=1.0)

    cancelled = handle.cancel()
    assert cancelled is True

    # The task should be cancelled (CancelledError is suppressed inside TasksPlugin).
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(handle._task, timeout=1.0)


# ---------------------------------------------------------------------------
# create() — basic execution
# ---------------------------------------------------------------------------


async def test_create_executes_coroutine() -> None:
    """create() actually executes the provided coroutine."""
    ran: list[bool] = []

    async def _work() -> None:
        ran.append(True)

    plugin = _build_plugin()
    plugin.create(_work())
    await asyncio.sleep(0)  # yield to the event loop

    assert ran == [True]


async def test_create_stores_strong_reference() -> None:
    """Tasks are kept in _owned_tasks while live, discarded when done."""

    async def _instant() -> None:
        pass

    plugin = _build_plugin()
    assert len(plugin._owned_tasks) == 0

    handle = plugin.create(_instant())
    # Before yielding, the task is in the registry.
    assert len(plugin._owned_tasks) == 1

    # Wait for the task to truly complete and for its done-callbacks to fire.
    await asyncio.wait_for(handle._task, timeout=1.0)
    # The done-callback (discard) fires synchronously when the task finishes,
    # but we may need another event loop tick for post-done cleanup.
    await asyncio.sleep(0)
    assert len(plugin._owned_tasks) == 0


# ---------------------------------------------------------------------------
# task_names
# ---------------------------------------------------------------------------


async def test_task_names_returns_live_names() -> None:
    """task_names() returns names of running tasks and excludes done ones."""
    stop = asyncio.Event()

    async def _live() -> None:
        await stop.wait()

    async def _instant() -> None:
        pass

    plugin = _build_plugin()
    plugin.create(_live(), name="alive")
    plugin.create(_instant(), name="gone")

    await asyncio.sleep(0)  # let _instant complete

    names = plugin.task_names()
    assert "alive" in names
    assert "gone" not in names

    stop.set()


# ---------------------------------------------------------------------------
# cancel_all
# ---------------------------------------------------------------------------


async def test_cancel_all_cancels_running_tasks() -> None:
    """cancel_all() cancels all running owned tasks."""
    started_1 = asyncio.Event()
    started_2 = asyncio.Event()

    async def _loop1() -> None:
        started_1.set()
        await asyncio.sleep(9999)

    async def _loop2() -> None:
        started_2.set()
        await asyncio.sleep(9999)

    plugin = _build_plugin()
    plugin.create(_loop1(), name="t1")
    plugin.create(_loop2(), name="t2")

    await started_1.wait()
    await started_2.wait()

    count = plugin.cancel_all()
    assert count == 2

    # Give the event loop a chance to propagate cancellations.
    await asyncio.sleep(0)

    # All owned tasks should now be done (cancelled).
    for task in plugin._owned_tasks:
        assert task.done()


async def test_cancel_all_does_not_count_done_tasks() -> None:
    """cancel_all() ignores already-done tasks and returns only cancelled count."""

    async def _instant() -> None:
        pass

    plugin = _build_plugin()
    plugin.create(_instant(), name="done_task")
    await asyncio.sleep(0)  # let it complete

    count = plugin.cancel_all()
    assert count == 0  # nothing to cancel; the task was already done


# ---------------------------------------------------------------------------
# Exception logging in create()
# ---------------------------------------------------------------------------


async def test_exception_in_owned_task_is_logged() -> None:
    """An exception in an owned task is logged via the app's wrapper logger."""
    wrapper = _build_wrapper()
    # Replace the logger with a mock so we can observe calls.
    wrapper.logger = MagicMock()
    plugin = TasksPlugin("tasks", wrapper)

    async def _boom() -> None:
        raise ValueError("deliberate failure")

    handle = plugin.create(_boom(), name="exploding_task")
    await asyncio.sleep(0.05)  # let the task run and fail

    assert handle.done
    # error() must have been called at least once with the task name.
    assert wrapper.logger.error.called
    call_args = wrapper.logger.error.call_args_list
    assert any("exploding_task" in str(args) or "exploding_task" in str(kwargs) for args, kwargs in call_args)


async def test_cancelled_task_is_not_logged_as_error() -> None:
    """A cancelled task is NOT logged at error level — only at trace."""
    wrapper = _build_wrapper()
    wrapper.logger = MagicMock()
    plugin = TasksPlugin("tasks", wrapper)

    stop = asyncio.Event()

    async def _waiting() -> None:
        await stop.wait()

    handle = plugin.create(_waiting(), name="cancelled_task")
    handle.cancel()
    # Give cancellation a chance to propagate.
    await asyncio.sleep(0.05)

    # error() must NOT have been called for a cancelled task.
    if wrapper.logger.error.called:
        for args, kwargs in wrapper.logger.error.call_args_list:
            assert "cancelled_task" not in str(args) + str(kwargs)


# ---------------------------------------------------------------------------
# gather_isolated
# ---------------------------------------------------------------------------


async def test_gather_isolated_returns_results_in_order() -> None:
    """Results are returned in the same order as the input coroutines."""

    async def _val(n: int) -> int:
        return n

    plugin = _build_plugin()
    results = await plugin.gather_isolated(_val(1), _val(2), _val(3))

    assert results == [1, 2, 3]


async def test_gather_isolated_empty_returns_empty() -> None:
    """An empty gather_isolated call returns an empty list immediately."""
    plugin = _build_plugin()
    results = await plugin.gather_isolated()
    assert results == []


async def test_gather_isolated_one_failure_siblings_complete() -> None:
    """A failure in one coroutine does not cancel its siblings."""
    completed: list[str] = []

    async def _good(name: str) -> str:
        completed.append(name)
        return name

    async def _bad() -> str:
        raise RuntimeError("intentional")

    plugin = _build_plugin()
    results = await plugin.gather_isolated(_good("a"), _bad(), _good("b"))

    # Siblings must have run.
    assert "a" in completed
    assert "b" in completed

    # Correct results: success values at indices 0, 2; exception at index 1.
    assert results[0] == "a"
    assert isinstance(results[1], RuntimeError)
    assert str(results[1]) == "intentional"
    assert results[2] == "b"


async def test_gather_isolated_exception_is_logged() -> None:
    """Exceptions from gather_isolated are logged through the wrapper logger."""
    wrapper = _build_wrapper()
    wrapper.logger = MagicMock()
    plugin = TasksPlugin("tasks", wrapper)

    async def _fail() -> None:
        raise ValueError("isolated failure")

    await plugin.gather_isolated(_fail())

    assert wrapper.logger.error.called
    call_args = wrapper.logger.error.call_args_list
    assert any(
        "isolated failure" in str(args) or "gather_isolated" in str(args) or "isolated failure" in str(kwargs)
        for args, kwargs in call_args
    )


async def test_gather_isolated_exception_instance_in_result() -> None:
    """The raised exception instance is present in the returned list."""
    exc = ValueError("specific error")

    async def _raise() -> None:
        raise exc

    plugin = _build_plugin()
    results = await plugin.gather_isolated(_raise())

    assert len(results) == 1
    assert results[0] is exc


async def test_gather_isolated_multiple_failures() -> None:
    """Multiple simultaneous failures are all captured without cancellations."""
    completed: list[int] = []

    async def _ok(n: int) -> int:
        completed.append(n)
        return n

    async def _fail(msg: str) -> int:
        raise RuntimeError(msg)

    plugin = _build_plugin()
    results = await plugin.gather_isolated(
        _fail("first"),
        _ok(10),
        _fail("second"),
        _ok(20),
    )

    assert completed == [10, 20]
    assert isinstance(results[0], RuntimeError)
    assert results[1] == 10
    assert isinstance(results[2], RuntimeError)
    assert results[3] == 20


# ---------------------------------------------------------------------------
# AppWrapper.tasks_plugin wiring (engine integration)
# ---------------------------------------------------------------------------


def test_app_wrapper_has_tasks_plugin_field() -> None:
    """AppWrapper exposes a tasks_plugin field (defaults to None)."""
    wrapper = _build_wrapper()
    assert wrapper.tasks_plugin is None


def test_app_wrapper_tasks_plugin_set() -> None:
    """The tasks_plugin field can be set to a TasksPlugin instance."""
    wrapper = _build_wrapper()
    plugin = TasksPlugin("tasks", wrapper)
    wrapper.tasks_plugin = plugin  # type: ignore[assignment]
    assert wrapper.tasks_plugin is plugin


async def test_cancel_all_called_via_tasks_plugin_reference() -> None:
    """cancel_all() is reachable via the wrapper.tasks_plugin reference."""
    wrapper = _build_wrapper()
    plugin = TasksPlugin("tasks", wrapper)
    wrapper.tasks_plugin = plugin  # type: ignore[assignment]

    started = asyncio.Event()

    async def _live() -> None:
        started.set()
        await asyncio.sleep(9999)

    plugin.create(_live(), name="test_task")
    await started.wait()

    # Simulate what the engine does:
    if wrapper.tasks_plugin is not None:
        wrapper.tasks_plugin.cancel_all()  # type: ignore[attr-defined]

    await asyncio.sleep(0)
    assert not plugin.task_names()


# ---------------------------------------------------------------------------
# Default task name
# ---------------------------------------------------------------------------


async def test_default_task_name_contains_app_name() -> None:
    """When no name= is supplied, the task name includes the app name."""

    async def _noop() -> None:
        pass

    plugin = _build_plugin()
    handle = plugin.create(_noop())
    assert "test_app" in handle.name
