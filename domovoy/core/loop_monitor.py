"""Detect and attribute event-loop stalls.

All apps share one asyncio event loop. A synchronous call in any of them (a
blocking socket connect, ``time.sleep``, a sync HTTP client) freezes every
other app for as long as it runs, and nothing in asyncio says so outside debug
mode. In production this starved other apps' scheduled callbacks every minute
without a single log line.

How it works:

- The loop schedules a cheap heartbeat every ``interval`` seconds.
- A daemon thread watches the heartbeat. Once it is stale by half the
  threshold, the thread samples the loop thread's current stack
  (``sys._current_frames``) on every check and walks it to find the owning app.
  Samples are taken *during* the stall, so they point at the blocking line.
- When the heartbeat runs again it measures how late it was. If that is over
  the threshold it hands the stall to ``on_block`` on the loop thread, so
  reporting (logging, HA notifications) never runs off-loop.
- A stall is attributed to an app only when every sample agrees on the same
  app and function. A busy loop (many short callbacks, e.g. 200 apps
  initializing at once) also delays the heartbeat, but its samples land in
  different code; blaming whichever callback was sampled would be wrong, so
  such stalls are reported as ``busy`` and unattributed.

The watcher thread only reads frames; it never calls into app objects beyond
``isinstance`` checks and plain attribute reads.
"""

from __future__ import annotations

import asyncio
import dataclasses
import sys
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from types import FrameType
from typing import TYPE_CHECKING

from domovoy.core.logging import get_logger

if TYPE_CHECKING:
    from domovoy.core.app_infra import AppWrapper

_logcore = get_logger(__name__)

# Frames kept in the reported stack (innermost last).
_MAX_STACK_FRAMES = 25
# Upper bound on the heartbeat/watch cadence, so a large threshold still
# samples the stall early instead of near its end.
_MAX_INTERVAL_SECONDS = 0.1


@dataclass(frozen=True, kw_only=True)
class LoopStallSample:
    """What the loop thread was executing while it was stalled."""

    wrapper: AppWrapper | None
    callback_id: str | None
    # ``path:line in function`` of the innermost frame owned by the app (or the
    # innermost frame when unattributed).
    location: str | None
    stack: str
    # Identifies "the same code": the owning wrapper plus the function the
    # location points at (not the line, so a CPU loop inside one method stays
    # consistent across samples).
    key: tuple[int | None, object]


@dataclass(frozen=True, kw_only=True)
class LoopStall:
    duration_seconds: float
    # First sample of the stall, with ``wrapper`` cleared when ``busy``.
    sample: LoopStallSample | None
    # Samples disagreed: the loop was saturated rather than stuck in one call.
    busy: bool = False


class EventLoopBlockMonitor:
    def __init__(
        self,
        *,
        threshold_seconds: float,
        on_block: Callable[[LoopStall], None],
    ) -> None:
        self.__threshold = threshold_seconds
        self.__interval = min(_MAX_INTERVAL_SECONDS, threshold_seconds / 5)
        self.__on_block = on_block
        self.__loop: asyncio.AbstractEventLoop | None = None
        self.__loop_thread_id: int | None = None
        self.__handle: asyncio.TimerHandle | None = None
        self.__thread: threading.Thread | None = None
        self.__stop = threading.Event()
        # Written by the loop thread, read by the watcher. A float assignment
        # is atomic under the GIL; the sample hand-off goes through the lock.
        self.__last_tick = 0.0
        self.__sample_lock = threading.Lock()
        self.__sample: LoopStallSample | None = None
        self.__busy = False

    def start(self) -> None:
        """Start monitoring the running loop. Call from the loop thread."""
        if self.__thread is not None:
            return
        self.__loop = asyncio.get_running_loop()
        self.__loop_thread_id = threading.get_ident()
        self.__last_tick = time.monotonic()
        self.__stop.clear()
        self.__handle = self.__loop.call_later(self.__interval, self.__tick)
        self.__thread = threading.Thread(target=self.__watch, name="domovoy-loop-monitor", daemon=True)
        self.__thread.start()

    def stop(self) -> None:
        self.__stop.set()
        if self.__handle is not None:
            self.__handle.cancel()
            self.__handle = None
        if self.__thread is not None:
            self.__thread.join(timeout=1)
            self.__thread = None

    def __tick(self) -> None:
        now = time.monotonic()
        late_by = now - self.__last_tick - self.__interval
        self.__last_tick = now
        with self.__sample_lock:
            sample, self.__sample = self.__sample, None
            busy, self.__busy = self.__busy, False

        if late_by >= self.__threshold:
            if busy and sample is not None:
                sample = dataclasses.replace(sample, wrapper=None, callback_id=None)
            try:
                self.__on_block(LoopStall(duration_seconds=late_by, sample=sample, busy=busy))
            except Exception as e:
                _logcore.exception("loop-stall handler failed", e)

        if self.__loop is not None and not self.__stop.is_set():
            self.__handle = self.__loop.call_later(self.__interval, self.__tick)

    def __watch(self) -> None:
        while not self.__stop.wait(self.__interval):
            stalled_for = time.monotonic() - self.__last_tick - self.__interval
            if stalled_for < self.__threshold / 2:
                continue
            with self.__sample_lock:
                first = self.__sample
            try:
                # Render the stack only for the first sample of a stall; later
                # samples only need the attribution key.
                sample = self.__take_sample(render=first is None)
            # Best effort, and no logging here: log handlers (ring buffer, SSE
            # subscribers) belong to the loop thread.
            except Exception:  # noqa: S112
                continue
            if sample is None:
                continue
            with self.__sample_lock:
                if self.__sample is None:
                    self.__sample = sample
                elif sample.key != self.__sample.key:
                    self.__busy = True

    def __take_sample(self, *, render: bool) -> LoopStallSample | None:
        if self.__loop_thread_id is None:
            return None
        frame = sys._current_frames().get(self.__loop_thread_id)  # noqa: SLF001 - the supported way to read another thread's stack
        if frame is None:
            return None
        return sample_from_frame(frame, render=render)


def sample_from_frame(frame: FrameType, *, render: bool = True) -> LoopStallSample:
    """Attribute a stack to an app and render it for the report."""
    from domovoy.applications import AppBaseWithoutConfig  # noqa: PLC0415 - avoid an import cycle
    from domovoy.core.app_infra import AppWrapper  # noqa: PLC0415
    from domovoy.plugins.plugins import AppPlugin  # noqa: PLC0415

    wrapper: AppWrapper | None = None
    # Innermost frame running a method of the app itself: the most useful
    # location. Plugin/wrapper frames only attribute the stall.
    app_frame: FrameType | None = None
    framework_frame: FrameType | None = None
    callback_id: str | None = None

    f: FrameType | None = frame
    while f is not None:
        code = f.f_code
        if code.co_argcount > 0 and code.co_varnames[0] == "self":
            obj = f.f_locals.get("self")
            found: object = None
            if isinstance(obj, AppBaseWithoutConfig):
                found = getattr(getattr(obj, "meta", None), "_wrapper", None)
                if isinstance(found, AppWrapper) and app_frame is None:
                    app_frame = f
            elif isinstance(obj, AppPlugin):
                found = obj._wrapper  # noqa: SLF001
            elif isinstance(obj, AppWrapper):
                found = obj
            if isinstance(found, AppWrapper):
                if wrapper is None:
                    wrapper = found
                if framework_frame is None:
                    framework_frame = f
        if callback_id is None and "callback_id" in code.co_varnames:
            value = f.f_locals.get("callback_id")
            if isinstance(value, str):
                callback_id = value
        f = f.f_back

    location_frame = app_frame or framework_frame or frame
    stack = ""
    if render:
        stack = "".join(traceback.format_list(traceback.extract_stack(frame)[-_MAX_STACK_FRAMES:]))
    return LoopStallSample(
        wrapper=wrapper,
        callback_id=callback_id,
        location=_format_location(location_frame),
        stack=stack,
        key=(id(wrapper) if wrapper is not None else None, location_frame.f_code),
    )


def _format_location(frame: FrameType) -> str:
    return f"{frame.f_code.co_filename}:{frame.f_lineno} in {frame.f_code.co_name}"
