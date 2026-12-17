from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

from domovoy.core.configuration import get_main_config
from domovoy.core.dependency_tracking.dependency_tracker import DependencyTracker
from domovoy.core.engine.active_engine import set_active_engine_for_app_registration
from domovoy.core.engine.engine import AppEngine
from domovoy.core.logging import get_logger
from domovoy.core.logging.http_json import JsonHtttpHandler
from domovoy.core.services.pip_dependencies import install_requirements
from domovoy.core.startup_summary import build_startup_summary

_logcore = get_logger(__name__)

# Use an asyncio.Event so stop_domovoy() can wake the loop immediately
# instead of waiting up to 5 s on a polling sleep.
_stop_event: asyncio.Event | None = None


def stop_domovoy() -> None:
    _logcore.info("Received Signal from App to stop Domovoy")
    if _stop_event is not None:
        _stop_event.set()


async def start(*, wait_for_all_tasks_before_exit: bool = True) -> None:
    global _stop_event
    _stop_event = asyncio.Event()
    app_engine = None
    dependency_tracker = None

    # Register SIGTERM so that `docker stop` / systemd / k8s SIGTERM
    # triggers graceful shutdown instead of an abrupt process kill.
    loop = asyncio.get_running_loop()

    def _on_signal(sig: int) -> None:
        _logcore.info("Received signal {sig}, initiating graceful shutdown", sig=signal.Signals(sig).name)
        stop_domovoy()

    loop.add_signal_handler(signal.SIGTERM, _on_signal, signal.SIGTERM)
    loop.add_signal_handler(signal.SIGHUP, _on_signal, signal.SIGHUP)

    try:
        _logcore.info("Starting Domovoy")

        # Emit a visible banner so dry-run is never mistaken for live.
        if get_main_config().dry_run:
            _logcore.info("")
            _logcore.info("=" * 80)
            _logcore.info("  DRY-RUN MODE ACTIVE")
            _logcore.info("  Reads and subscriptions are REAL.")
            _logcore.info("  Service calls, fire_event, ServEnt writes, and outbound")
            _logcore.info("  HTTP/notify sends are LOGGED AND SKIPPED (no mutations).")
            _logcore.info("=" * 80)
            _logcore.info("")

        _logcore.trace("Inserting App path into Python PATH")
        app_path = get_main_config().app_path
        app_path = Path(app_path).resolve()

        parent_app_path = (app_path / os.pardir).resolve()

        _logcore.trace(
            "Inserting Parent Path: `{parent_app_path}` of App Path: `{app_path}` to PYTHON_PATH",
            parent_app_path=parent_app_path,
            app_path=app_path,
        )
        sys.path.insert(0, str(parent_app_path))

        install_requirements()

        _logcore.trace("Initializing App Engine")
        app_engine = AppEngine(request_shutdown=stop_domovoy)
        set_active_engine_for_app_registration(app_engine)

        await app_engine.start()

        _logcore.trace("Initializing Dependency Tracker")
        dependency_tracker = DependencyTracker(str(app_path), app_engine)

        await dependency_tracker.start()

        # Emit a structured startup summary after all initial app
        # registrations have settled (or timed out).  The summary line answers
        # "what happened at startup?" without requiring log grep.
        config = get_main_config()
        summary = await build_startup_summary(app_engine, config)
        _logcore.info(summary.one_line())

        await loop_until_exit()

    except asyncio.CancelledError:
        _logcore.warning("Received cancellation during shutdown")
        raise
    except Exception as e:
        _logcore.exception("{e}", e=e)
    finally:
        # Wrap each shutdown step in its own try/except so that a
        # failure in one step does not skip the remaining cleanup steps.
        _logcore.info("Stopping Domovoy")

        if app_engine is not None:
            try:
                await app_engine.stop()
            except Exception as e:
                _logcore.exception("Error stopping app engine: {e}", e=e)

        if dependency_tracker is not None:
            try:
                dependency_tracker.stop()
            except Exception as e:
                _logcore.exception("Error stopping dependency tracker: {e}", e=e)

        if wait_for_all_tasks_before_exit:
            try:
                pending_tasks = [t for t in asyncio.all_tasks() if t != asyncio.current_task()]

                _logcore.warning(
                    "Cancelling remaining {pending_tasks} tasks",
                    pending_tasks=len(pending_tasks),
                )

                for t in pending_tasks:
                    _logcore.trace(t)
                    t.cancel()

                await asyncio.gather(*pending_tasks, return_exceptions=True)
            except Exception as e:
                _logcore.exception("Error cancelling pending tasks: {e}", e=e)

        try:
            _logcore.info("Stopping HttpLoggers")
            JsonHtttpHandler.shutdown()
        except Exception as e:
            _logcore.exception("Error shutting down HTTP loggers: {e}", e=e)

        _logcore.info("Domovoy Terminated")


async def loop_until_exit() -> None:
    # Wait on an asyncio.Event instead of polling with sleep(5).
    # CancelledError is intentionally not caught here -- let it propagate so that
    # the task reports proper cancellation to the caller rather than completing
    # "normally" (which would violate the asyncio cancellation contract).
    if _stop_event is not None:
        await _stop_event.wait()
    else:
        # Fallback: should not happen in normal operation.
        await asyncio.get_running_loop().create_future()
