from __future__ import annotations

import asyncio

import pytest

import domovoy.core.task_utils as task_utils_module
from domovoy.core.task_utils import cancel_all_pending_tasks, run_and_forget_task


@pytest.fixture(autouse=True)
def _isolate_running_tasks():
    """Snapshot and restore _running_tasks around each test to prevent state leakage."""
    original = set(task_utils_module._running_tasks)
    task_utils_module._running_tasks.clear()
    yield
    # Cancel any tasks the test left behind, then restore the original snapshot.
    for t in task_utils_module._running_tasks:
        t.cancel()
    task_utils_module._running_tasks.clear()
    task_utils_module._running_tasks.update(original)


class TestCancelAllPendingTasksNaming:
    """Verify the typo fix: cancel_all_pending_taks -> cancel_all_pending_tasks."""

    def test_correct_name_is_importable(self):
        """The correctly-spelled function should be importable."""
        assert callable(cancel_all_pending_tasks)

    def test_old_typo_name_does_not_exist(self):
        """The old misspelled name should no longer exist in the module."""
        assert not hasattr(task_utils_module, "cancel_all_pending_taks")


class TestCancelAllPendingTasks:
    """Verify cancel_all_pending_tasks cancels running tasks."""

    async def test_cancels_pending_tasks(self):
        """All tracked tasks should be cancelled when cancel_all_pending_tasks is called."""
        task_utils_module._running_tasks.clear()

        completed = False

        async def long_running():
            nonlocal completed
            await asyncio.sleep(10)
            completed = True

        run_and_forget_task(long_running(), name="test_task")

        assert len(task_utils_module._running_tasks) == 1

        cancel_all_pending_tasks()

        # Allow the event loop to process the cancellation
        await asyncio.sleep(0.01)

        assert completed is False
        # Task should have been removed from the set by the done callback
        assert len(task_utils_module._running_tasks) == 0

    async def test_cancel_with_no_tasks(self):
        """Calling cancel_all_pending_tasks with no tasks should not raise."""
        task_utils_module._running_tasks.clear()
        cancel_all_pending_tasks()  # Should not raise


class TestRunAndForgetTask:
    """Verify run_and_forget_task tracks and cleans up tasks."""

    async def test_task_is_tracked(self):
        """A task created via run_and_forget_task should be in _running_tasks."""
        task_utils_module._running_tasks.clear()

        async def noop():
            pass

        run_and_forget_task(noop(), name="noop_task")
        assert len(task_utils_module._running_tasks) >= 1

        # Let the task complete
        await asyncio.sleep(0.01)

    async def test_completed_task_is_removed(self):
        """A completed task should be removed from _running_tasks by the done callback."""
        task_utils_module._running_tasks.clear()

        async def quick():
            pass

        run_and_forget_task(quick(), name="quick_task")
        await asyncio.sleep(0.05)

        assert len(task_utils_module._running_tasks) == 0
