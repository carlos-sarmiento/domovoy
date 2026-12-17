"""Run the engine and app-sync side by side in one container.

The supervisor is not PID 1; the image runs it under tini, which reaps
orphans and forwards signals. It owns two children:

- the engine (`domovoy run ...`). When the engine exits on its own, the
  supervisor stops app-sync and exits with the engine's code, so the
  container's restart policy handles a crash exactly as before.
- app-sync (`python -m domovoy.appsync`). It is restarted with a backoff
  when it dies, and never takes the engine down.

SIGUSR1 from app-sync restarts only the engine process: SIGTERM, a grace
period for its graceful shutdown, SIGKILL if needed, then a fresh start.
SIGTERM or SIGINT to the supervisor stops both children and exits.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Sequence

from domovoy.appsync.config import AppSyncConfigError, load_config

log = logging.getLogger("domovoy.supervise")

ENGINE_STOP_GRACE_SECONDS = 60
SYNC_BACKOFF_SECONDS = (5, 15, 60, 300)
# app-sync that stays up this long resets the backoff.
SYNC_STABLE_SECONDS = 600
SUPERVISOR_PID_ENV = "DOMOVOY_SUPERVISOR_PID"


def exit_status(returncode: int) -> int:
    """Shell-style status: a child killed by signal N exits 128 + N (SIGKILL 137).

    Popen reports a signal as a negative return code; passed through as is,
    -9 would become exit 247.
    """
    return 128 - returncode if returncode < 0 else returncode


class Supervisor:
    def __init__(self, engine_cmd: Sequence[str], sync_cmd: Sequence[str], *, poll_seconds: float = 0.5) -> None:
        self.engine_cmd = list(engine_cmd)
        self.sync_cmd = list(sync_cmd)
        self.poll_seconds = poll_seconds
        self.engine: subprocess.Popen[bytes] | None = None
        self.sync: subprocess.Popen[bytes] | None = None
        self.sync_started = 0.0
        self.sync_failures = 0
        self.sync_next_start = 0.0
        self.restart_requested = False
        self.stop_requested = False

    # -------------------------------------------------------------- signals

    def _on_restart(self, _signum: int, _frame: object) -> None:
        self.restart_requested = True

    def _on_stop(self, _signum: int, _frame: object) -> None:
        self.stop_requested = True

    def install_signal_handlers(self) -> None:
        signal.signal(signal.SIGUSR1, self._on_restart)
        signal.signal(signal.SIGTERM, self._on_stop)
        signal.signal(signal.SIGINT, self._on_stop)

    # ------------------------------------------------------------- children

    def start_engine(self) -> None:
        log.info("starting engine: %s", " ".join(self.engine_cmd))
        self.engine = subprocess.Popen(self.engine_cmd)

    def start_sync(self) -> None:
        env = {**os.environ, SUPERVISOR_PID_ENV: str(os.getpid())}
        log.info("starting app-sync")
        self.sync = subprocess.Popen(self.sync_cmd, env=env)
        self.sync_started = time.monotonic()

    @staticmethod
    def stop(child: subprocess.Popen[bytes] | None, grace: float) -> int | None:
        if child is None or child.poll() is not None:
            return None if child is None else child.returncode
        child.terminate()
        try:
            return child.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            log.warning("pid %d did not stop within %.0f s; killing it", child.pid, grace)
            child.kill()
            return child.wait()

    def restart_engine(self) -> None:
        log.info("restarting engine (requested by app-sync)")
        self.stop(self.engine, ENGINE_STOP_GRACE_SECONDS)
        self.start_engine()

    def _check_sync(self) -> None:
        now = time.monotonic()
        if self.sync is not None:
            code = self.sync.poll()
            if code is None:
                if now - self.sync_started >= SYNC_STABLE_SECONDS:
                    self.sync_failures = 0
                return
            self.sync_failures += 1
            delay = SYNC_BACKOFF_SECONDS[min(self.sync_failures, len(SYNC_BACKOFF_SECONDS)) - 1]
            log.error("app-sync exited with %d; restarting it in %d s", code, delay)
            self.sync = None
            self.sync_next_start = now + delay
        if now >= self.sync_next_start:
            self.start_sync()

    # ----------------------------------------------------------------- loop

    def run(self) -> int:
        self.install_signal_handlers()
        self.start_engine()
        self.start_sync()
        while True:
            if self.stop_requested:
                log.info("stopping")
                self.stop(self.sync, 10)
                code = self.stop(self.engine, ENGINE_STOP_GRACE_SECONDS)
                return 0 if code is None else exit_status(code)
            if self.restart_requested:
                self.restart_requested = False
                self.restart_engine()
            code = self.engine.poll() if self.engine is not None else 1
            if code is not None:
                log.error("engine exited with %d; stopping app-sync and exiting", code)
                self.stop(self.sync, 10)
                return exit_status(code)
            self._check_sync()
            time.sleep(self.poll_seconds)


def default_sync_cmd() -> list[str]:
    return [sys.executable, "-m", "domovoy.appsync"]


def supervise(engine_cmd: Sequence[str]) -> int:
    """Validate the app-sync environment, then run both children."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if not engine_cmd:
        log.error("domovoy supervise needs the engine command after --")
        return 2
    try:
        load_config()
    except AppSyncConfigError as exc:
        log.error("%s", exc)
        return 2
    return Supervisor(engine_cmd, default_sync_cmd()).run()
