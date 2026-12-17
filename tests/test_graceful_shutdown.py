from __future__ import annotations

import asyncio

import pytest

import domovoy.app as app_module
from domovoy.app import stop_domovoy


@pytest.fixture(autouse=True)
def _restore_stop_event():
    """Restore the global _stop_event after each test so mutations don't leak."""
    original = app_module._stop_event
    yield
    app_module._stop_event = original


class TestGracefulShutdown:
    """Tests for the shutdown mechanism in domovoy.app.

    shutdown is now event-based (asyncio.Event) rather than polling
    a _is_running flag every 5 s.  stop_domovoy() sets the event, and
    loop_until_exit() awaits it.
    """

    async def test_stop_domovoy_sets_event(self) -> None:
        """stop_domovoy() must set _stop_event so loop_until_exit() unblocks."""
        event = asyncio.Event()
        app_module._stop_event = event

        assert not event.is_set()
        stop_domovoy()
        assert event.is_set()

    async def test_stop_domovoy_when_no_event(self) -> None:
        """stop_domovoy() is safe to call when _stop_event is None."""
        app_module._stop_event = None
        # Should not raise
        stop_domovoy()

    async def test_loop_until_exit_stops_when_event_set(self) -> None:
        """loop_until_exit() returns promptly when the event is set."""
        event = asyncio.Event()
        app_module._stop_event = event

        loop = asyncio.get_running_loop()
        loop.call_later(0.05, event.set)

        # Should return within the timeout (well under 5 s)
        await asyncio.wait_for(app_module.loop_until_exit(), timeout=2.0)

    async def test_loop_until_exit_handles_cancellation(self) -> None:
        """loop_until_exit() propagates CancelledError correctly.

        CancelledError must NOT be swallowed -- the caller should see it
        so that asyncio.gather and other callers observe proper task cancellation.
        """
        event = asyncio.Event()
        app_module._stop_event = event

        task = asyncio.create_task(app_module.loop_until_exit())

        await asyncio.sleep(0.02)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
