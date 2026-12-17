"""Collect-only registration context.

Importing an app module normally schedules *real* engine registration via
:func:`domovoy.applications.registration.register_app`. That requires a running
:class:`~domovoy.core.engine.engine.AppEngine` (via ``get_active_engine()``) and
an asyncio event loop, so it cannot be used to statically inspect what an app
file registers.

This module provides a **collect-only mode**: a context under which importing an
app module *records* each ``register_app`` / ``register_app_multiple`` call into
an in-memory list, without touching the engine, the event loop, or Home
Assistant. It is the foundation for:

- **``domovoy validate``**: a fast, offline pre-flight that imports
  app files and inspects their registrations.
- **The public ``domovoy.testing`` harness**: imports real
  production app modules and needs their registrations without an engine.
- **Dry-run**: enumerate what would be registered before wiring a
  write-guarded engine.

Public API::

    from domovoy.core.collect import collect_registrations, CollectedApp

    result = collect_registrations(paths, app_suffix="_apps")
    apps: list[CollectedApp] = result.apps

Lower-level primitives (:func:`collecting`, :func:`record_registration`,
:func:`is_collecting`) let the registration layer hook into an active collector
without importing engine machinery.
"""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# Collected registration record
# ---------------------------------------------------------------------------


@dataclass
class CollectedApp:
    """A single ``register_app`` call captured under collect-only mode.

    ``app_class`` / ``config`` are the *actual objects* passed to
    ``register_app`` — the config instance is captured as-is, which lets callers
    (validate, the testing harness) instantiate the app or inspect its config.
    """

    app_name: str
    app_class: type
    config: object | None
    module_name: str
    app_file_path: str
    logging_config_name: str | None = None
    #: True when the registration was marked ``ignore=True``. Recorded (not
    #: dropped) so validate can report suffix/ignore state accurately.
    ignored: bool = False


@dataclass
class RegistrationCollector:
    """Accumulates :class:`CollectedApp` records during a collect-only import.

    ``app_suffix`` lets the registration layer resolve the suffix without a main
    config being set (validate runs offline, before any engine/config is
    installed). It defaults to the framework default ``"_apps"``.
    """

    app_suffix: str = "_apps"
    apps: list[CollectedApp] = field(default_factory=list)
    #: Registrations from files that do NOT end in ``{app_suffix}.py``. In the
    #: real engine these are dropped with an error log; here we record them so
    #: validate can emit a suffix-mismatch finding.
    suffix_mismatches: list[CollectedApp] = field(default_factory=list)

    def record(self, app: CollectedApp) -> None:
        self.apps.append(app)

    def record_suffix_mismatch(self, app: CollectedApp) -> None:
        self.suffix_mismatches.append(app)


# ---------------------------------------------------------------------------
# Active-collector context
# ---------------------------------------------------------------------------

_active_collector: contextvars.ContextVar[RegistrationCollector | None] = contextvars.ContextVar(
    "domovoy_active_collector",
    default=None,
)


def is_collecting() -> bool:
    """Return True when a collect-only context is active on the current context."""
    return _active_collector.get() is not None


def get_active_collector() -> RegistrationCollector | None:
    """Return the active collector, or ``None`` when not in collect-only mode."""
    return _active_collector.get()


@contextlib.contextmanager
def collecting(app_suffix: str = "_apps") -> Iterator[RegistrationCollector]:
    """Activate collect-only mode for the duration of the ``with`` block.

    While active, ``register_app`` / ``register_app_multiple`` record into the
    yielded :class:`RegistrationCollector` instead of scheduling engine
    registration.

    :param app_suffix: The configured app suffix, used to classify
        suffix-mismatched registrations (validate reports these as warnings).
    """
    collector = RegistrationCollector(app_suffix=app_suffix)
    token = _active_collector.set(collector)
    try:
        yield collector
    finally:
        _active_collector.reset(token)


# ---------------------------------------------------------------------------
# High-level collector: import app files and return their registrations
# ---------------------------------------------------------------------------


@dataclass
class CollectResult:
    """Outcome of :func:`collect_registrations`.

    ``apps`` are the registrations captured across every file that imported
    cleanly. ``import_errors`` maps a file path to the exception raised while
    importing it (syntax errors, HA-dependent import failures, etc.) so callers
    can surface them as findings rather than crashing.
    """

    apps: list[CollectedApp] = field(default_factory=list)
    import_errors: dict[str, BaseException] = field(default_factory=dict)
    #: Registrations found in files whose name does not end in ``{app_suffix}.py``.
    suffix_mismatches: list[CollectedApp] = field(default_factory=list)


def iter_app_files(paths: list[str], app_suffix: str) -> list[Path]:
    """Return the sorted list of app files reachable from *paths*.

    A path may be a single file (returned as-is regardless of suffix — the caller
    asked for it explicitly) or a directory (walked recursively for
    ``*{app_suffix}.py`` files).
    """
    result: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        p = Path(raw).resolve()
        if p.is_file():
            if p not in seen:
                seen.add(p)
                result.append(p)
        elif p.is_dir():
            for candidate in sorted(p.rglob(f"*{app_suffix}.py")):
                rc = candidate.resolve()
                if rc not in seen:
                    seen.add(rc)
                    result.append(rc)
    return sorted(result)


def collect_registrations(
    paths: list[str],
    *,
    app_suffix: str = "_apps",
) -> CollectResult:
    """Import the app files under *paths* in collect-only mode and return their registrations.

    This imports each app file as a standalone module (bypassing the engine's
    dependency-graph reloader) with collect-only mode active, so every
    ``register_app`` call is captured without touching the engine, the event
    loop, or Home Assistant.

    Import failures (syntax errors, missing dependencies, HA-dependent code that
    runs at import time) are captured per-file in
    :attr:`CollectResult.import_errors` rather than propagated — the caller
    decides how to report them.

    :param paths: Files and/or directories to scan.
    :param app_suffix: Suffix identifying app files inside directories.
    """
    import importlib.util  # noqa: PLC0415
    import sys  # noqa: PLC0415
    import uuid  # noqa: PLC0415

    files = iter_app_files(paths, app_suffix)
    result = CollectResult()

    with collecting(app_suffix) as collector:
        for file in files:
            # Use a unique synthetic module name so re-importing the same path
            # (or two files with the same basename) never collides in
            # sys.modules and always executes module-level register_app calls.
            module_name = f"_domovoy_collect_{uuid.uuid4().hex}"
            try:
                spec = importlib.util.spec_from_file_location(module_name, str(file))
                if spec is None or spec.loader is None:
                    msg = f"Could not create an import spec for {file}"
                    raise ImportError(msg)  # noqa: TRY301
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                try:
                    # Importing an app file may execute arbitrary code (same
                    # trust as running domovoy). Report ANY failure — including
                    # SystemExit / KeyboardInterrupt raised at import time — as a
                    # finding rather than crashing the validator.
                    spec.loader.exec_module(module)
                except BaseException as exc:
                    result.import_errors[str(file)] = exc
                finally:
                    sys.modules.pop(module_name, None)
            except BaseException as exc:
                result.import_errors[str(file)] = exc

        result.apps = list(collector.apps)
        result.suffix_mismatches = list(collector.suffix_mismatches)

    return result
