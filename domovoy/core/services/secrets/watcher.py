from __future__ import annotations

import threading
from pathlib import Path

from watchdog.events import (
    FileCreatedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.observers import Observer

from domovoy.core.logging import get_logger
from domovoy.core.services.secrets.vault import SecretsVault

_logcore = get_logger(__name__)


class _SecretsFileHandler(FileSystemEventHandler):
    def __init__(self, secrets_file: str, vault: SecretsVault) -> None:
        super().__init__()
        self._secrets_file = str(Path(secrets_file).resolve())
        self._vault = vault
        # Guards _timer and _stopped, and serializes vault.load() so a rapid
        # burst of events cannot run two loads concurrently on different threads.
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._stopped = False

    def _matches(self, path: str | bytes | None) -> bool:
        if path is None:
            return False
        if isinstance(path, bytes):
            path = path.decode()
        return str(Path(path).resolve()) == self._secrets_file

    def _schedule_reload(self, event: FileSystemEvent) -> None:
        # Atomic-rename saves (sops, ansible-vault, mv, editor atomic-save) emit
        # moved/created events rather than modified, and replace the watched
        # inode entirely, so all three paths must trigger a reload.
        matched = self._matches(event.src_path)
        if isinstance(event, FileMovedEvent):
            matched = matched or self._matches(event.dest_path)

        if not matched:
            return

        with self._lock:
            if self._stopped:
                return
            if self._timer is not None and self._timer.is_alive():
                self._timer.cancel()
            self._timer = threading.Timer(0.5, self._reload)
            self._timer.start()

    def on_modified(self, event: FileModifiedEvent) -> None:  # type: ignore
        self._schedule_reload(event)

    def on_created(self, event: FileCreatedEvent) -> None:  # type: ignore
        self._schedule_reload(event)

    def on_moved(self, event: FileMovedEvent) -> None:  # type: ignore
        self._schedule_reload(event)

    def _reload(self) -> None:
        # Hold the lock across load() so a debounce timer that fired just before
        # stop() (or two timers racing the cancel boundary) cannot run
        # overlapping loads, and so a reload cannot start after stop().
        with self._lock:
            if self._stopped:
                return
            if self._timer is not threading.current_thread():
                # A newer timer superseded this one at the debounce boundary.
                return
            self._timer = None
            _logcore.info("Secrets file changed, reloading vault")
            self._vault.load()

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None


class SecretsFileWatcher:
    def __init__(self, secrets_file: str, vault: SecretsVault) -> None:
        self._secrets_file = secrets_file
        self._vault = vault
        self._observer: Observer | None = None  # pyright: ignore[reportInvalidTypeForm] -- watchdog.Observer is a class obtained via _get_observer_cls(); pyright can't see its type
        self._handler: _SecretsFileHandler | None = None

    def start(self) -> None:
        watch_dir = str(Path(self._secrets_file).parent)
        self._handler = _SecretsFileHandler(self._secrets_file, self._vault)
        self._observer = Observer()  # pyright: ignore[reportInvalidTypeForm]
        self._observer.schedule(self._handler, watch_dir, recursive=False)  # pyright: ignore[reportOptionalMemberAccess]
        self._observer.start()  # pyright: ignore[reportOptionalMemberAccess]
        _logcore.info("Watching secrets file for changes: {path}", path=self._secrets_file)

    def stop(self) -> None:
        if self._handler is not None:
            # Cancel any pending debounce timer before the observer stops so a
            # reload cannot fire against a tearing-down vault.
            self._handler.stop()
            self._handler = None
        if self._observer is not None:
            self._observer.stop()
            self._observer.join()
            self._observer = None
            _logcore.info("Stopped watching secrets file")
