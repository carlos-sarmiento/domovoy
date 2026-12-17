"""The app-sync process started by `domovoy supervise`."""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading

from domovoy.appsync.config import AppSyncConfigError, load_config
from domovoy.appsync.supervisor import SUPERVISOR_PID_ENV
from domovoy.appsync.sync import AppSync, signal_supervisor

log = logging.getLogger("domovoy.appsync")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        config = load_config()
    except AppSyncConfigError as exc:
        log.error("%s", exc)
        return 2
    supervisor_pid = os.environ.get(SUPERVISOR_PID_ENV)
    # Signal only the supervisor that started this process; anything else
    # would be killed by SIGUSR1's default action.
    restart = (
        signal_supervisor(int(supervisor_pid))
        if supervisor_pid and supervisor_pid.isdigit() and int(supervisor_pid) == os.getppid()
        else None
    )
    if restart is None:
        log.warning("not started by domovoy supervise: dependency changes will ask a person to restart")
    sync = AppSync(config, request_restart=restart)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    log.info("app-sync following %s of %s every %.0f s", config.branch, config.remote, config.interval_seconds)
    while not stop.is_set():
        sync.run_once()
        stop.wait(config.interval_seconds)
    return 0


if __name__ == "__main__":
    sys.exit(main())
