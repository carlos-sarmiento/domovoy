from __future__ import annotations

import threading
from pathlib import Path
from typing import Protocol

from watchdog.events import (
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileSystemEventHandler,
)

from domovoy.core.logging import get_logger

_logcore = get_logger(__name__)


class ReloadPythonFileWatcher(FileSystemEventHandler):
    class LoadOrReloadCallback(Protocol):
        def __call__(self, filepath: str, *, is_deletion: bool) -> None: ...

    __timer_per_file: dict[str, threading.Timer]
    # Content mtime of each file when its last reload was dispatched.
    __mtime_at_reload: dict[str, int]

    def __init__(self, load_or_reload_callback: LoadOrReloadCallback) -> None:
        super().__init__()
        self.__timer_per_file = {}
        self.__mtime_at_reload = {}
        self.__module_load_callback = load_or_reload_callback
        # Guards __timer_per_file and __stopped so debounce cancel/schedule and
        # the fire-time re-check are atomic against each other and against stop().
        self.__lock = threading.Lock()
        self.__stopped = False

    def __process_event(self, path: str, *, is_deletion: bool) -> None:
        if not path.endswith(".py"):
            return

        with self.__lock:
            if self.__stopped:
                return

            existing = self.__timer_per_file.get(path)
            if existing is not None:
                # cancel() is a no-op once the timer function has started, but
                # __notify re-checks the current timer under the lock before
                # invoking the callback, so a fired-but-superseded timer bails
                # out instead of producing a duplicate reload.
                existing.cancel()

            timer = threading.Timer(
                interval=0.5,
                function=self.__notify,
                kwargs={"filepath": path, "is_deletion": is_deletion},
            )
            self.__timer_per_file[path] = timer
            timer.start()

    def __notify(self, filepath: str, *, is_deletion: bool) -> None:
        with self.__lock:
            if self.__stopped:
                return
            # If a newer save landed on the debounce boundary, a fresh timer has
            # replaced ours; defer to it and drop this stale notification.
            if self.__timer_per_file.get(filepath) is not threading.current_thread():
                return
            # This timer won: remove its now-dead entry so the map does not grow
            # one dead Timer per path touched over the process lifetime.
            del self.__timer_per_file[filepath]

        mtime = None if is_deletion else _mtime_ns(filepath)
        with self.__lock:
            if mtime is None:
                self.__mtime_at_reload.pop(filepath, None)
            else:
                self.__mtime_at_reload[filepath] = mtime

        _logcore.trace("Detected File Change: {filepath}", filepath=filepath)
        self.__module_load_callback(filepath, is_deletion=is_deletion)

    def stop(self) -> None:
        """Cancel all pending debounce timers and refuse to schedule new ones.

        Called during shutdown so a timer cannot fire against a tearing-down
        engine/loop after the observer has been stopped.
        """
        with self.__lock:
            self.__stopped = True
            for timer in self.__timer_per_file.values():
                timer.cancel()
            self.__timer_per_file.clear()

    def on_moved(self, event: FileMovedEvent) -> None:  # type: ignore
        super().on_moved(event)
        self.__process_event(str(event.src_path), is_deletion=True)
        self.__process_event(str(event.dest_path), is_deletion=False)

    def on_created(self, event: FileCreatedEvent) -> None:  # type: ignore
        super().on_created(event)
        self.__process_event(str(event.src_path), is_deletion=False)

    def on_deleted(self, event: FileDeletedEvent) -> None:  # type: ignore
        super().on_deleted(event)
        self.__process_event(str(event.src_path), is_deletion=True)

    def on_modified(self, event: FileModifiedEvent) -> None:  # type: ignore
        super().on_modified(event)
        path = str(event.src_path)
        # inotify reports chmod/chown as a modification. Skip events that left
        # the content untouched (mtime unchanged since the last reload), or a
        # permission fix-up right after a deploy restarts every affected app a
        # second time.
        mtime = _mtime_ns(path)
        with self.__lock:
            if mtime is not None and self.__mtime_at_reload.get(path) == mtime:
                return
        self.__process_event(path, is_deletion=False)


def _mtime_ns(path: str) -> int | None:
    try:
        return Path(path).stat().st_mtime_ns
    except OSError:
        return None
