"""Regression tests for thread-safe reload and watcher hardening.

Covers the hot-reload pipeline and file watcher, and the secrets vault
watcher.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import threading
import time
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from watchdog.events import FileCreatedEvent, FileModifiedEvent, FileMovedEvent

import domovoy.core.dependency_tracking.dependency_tracker as dt
from domovoy.core.dependency_tracking import deepreload
from domovoy.core.dependency_tracking.dependency_tracker import (
    DependencyTracker,
    ModuleTrackingRecord,
)
from domovoy.core.dependency_tracking.file_watcher import ReloadPythonFileWatcher
from domovoy.core.services.secrets.vault import SecretsVault
from domovoy.core.services.secrets.watcher import SecretsFileWatcher, _SecretsFileHandler


class _FakeEvent:
    is_directory = False

    def __init__(self, src: str) -> None:
        self.src_path = src


def _noop_callback(filepath: str, *, is_deletion: bool) -> None:
    del filepath, is_deletion


def _make_tracker(app_path: str = "/apps") -> DependencyTracker:
    tracker = DependencyTracker.__new__(DependencyTracker)
    tracker._DependencyTracker__dependencies = {}  # type: ignore[attr-defined]
    tracker._DependencyTracker__app_path = app_path  # type: ignore[attr-defined]
    tracker._DependencyTracker__app_path_prefix = os.path.normpath(app_path) + os.sep  # type: ignore[attr-defined]
    tracker._DependencyTracker__app_package = Path(app_path).name  # type: ignore[attr-defined]
    return tracker


# --------------------------------------------------------------------------
# File watcher debounce / stop semantics
# --------------------------------------------------------------------------


class TestFileWatcherDebounce:
    def test_single_notification_for_rapid_changes(self, tmp_path) -> None:
        calls: list[str] = []
        target = str(tmp_path / "x_apps.py")

        def callback(filepath: str, *, is_deletion: bool) -> None:
            del is_deletion
            calls.append(filepath)

        watcher = ReloadPythonFileWatcher(callback)
        for _ in range(5):
            watcher.on_modified(_FakeEvent(target))  # type: ignore[arg-type]
            time.sleep(0.02)

        time.sleep(0.8)
        assert calls == [target], "rapid saves should debounce to one notification"

    def test_metadata_only_change_does_not_reload_again(self, tmp_path) -> None:
        # A permission guard's chown/chmod right after a deploy arrives
        # as a modification; it must not restart the file's apps a second time.
        calls: list[str] = []
        target = tmp_path / "w_apps.py"
        target.write_text("a = 1\n")

        def callback(filepath: str, *, is_deletion: bool) -> None:
            del is_deletion
            calls.append(filepath)

        watcher = ReloadPythonFileWatcher(callback)
        watcher.on_modified(_FakeEvent(str(target)))  # type: ignore[arg-type]
        time.sleep(0.8)
        assert calls == [str(target)]

        target.chmod(0o660)  # metadata only
        watcher.on_modified(_FakeEvent(str(target)))  # type: ignore[arg-type]
        time.sleep(0.8)
        assert calls == [str(target)]

        target.write_text("a = 2\n")
        os.utime(target, ns=(target.stat().st_atime_ns, target.stat().st_mtime_ns + 1_000_000))
        watcher.on_modified(_FakeEvent(str(target)))  # type: ignore[arg-type]
        time.sleep(0.8)
        assert calls == [str(target), str(target)]

    def test_timer_map_does_not_grow_after_fire(self, tmp_path) -> None:
        watcher = ReloadPythonFileWatcher(_noop_callback)
        watcher.on_modified(_FakeEvent(str(tmp_path / "y_apps.py")))  # type: ignore[arg-type]
        time.sleep(0.8)
        internal = watcher._ReloadPythonFileWatcher__timer_per_file  # type: ignore[attr-defined]
        assert internal == {}, "fired timer entry must be pruned"

    def test_stop_cancels_pending_timer(self, tmp_path) -> None:
        calls: list[str] = []

        def callback(filepath: str, *, is_deletion: bool) -> None:
            del is_deletion
            calls.append(filepath)

        watcher = ReloadPythonFileWatcher(callback)
        watcher.on_modified(_FakeEvent(str(tmp_path / "z_apps.py")))  # type: ignore[arg-type]
        watcher.stop()
        time.sleep(0.8)
        assert calls == [], "stop() must cancel pending debounce timers"

    def test_stop_refuses_new_events(self, tmp_path) -> None:
        calls: list[str] = []

        def callback(filepath: str, *, is_deletion: bool) -> None:
            del is_deletion
            calls.append(filepath)

        watcher = ReloadPythonFileWatcher(callback)
        watcher.stop()
        watcher.on_modified(_FakeEvent(str(tmp_path / "z_apps.py")))  # type: ignore[arg-type]
        time.sleep(0.8)
        assert calls == []

    def test_non_python_files_ignored(self, tmp_path) -> None:
        calls: list[str] = []

        def callback(filepath: str, *, is_deletion: bool) -> None:
            del is_deletion
            calls.append(filepath)

        watcher = ReloadPythonFileWatcher(callback)
        watcher.on_modified(_FakeEvent(str(tmp_path / "notes.txt")))  # type: ignore[arg-type]
        time.sleep(0.8)
        assert calls == []


# --------------------------------------------------------------------------
# App-path containment must respect separators
# --------------------------------------------------------------------------


class TestAppPathContainment:
    def test_sibling_prefix_dir_is_not_inside(self) -> None:
        tracker = _make_tracker("/srv/u/apps")
        check = tracker._DependencyTracker__is_inside_app_path  # type: ignore[attr-defined]
        assert check("/srv/u/apps/foo.py") is True
        assert check("/srv/u/apps/sub/foo.py") is True
        assert check("/srv/u/apps") is True
        assert check("/srv/u/apps2/foo.py") is False
        assert check("/srv/u/appsX/foo.py") is False
        assert check("/other/place.py") is False


# --------------------------------------------------------------------------
# Recursion cycle guard + deletion cleanup
# --------------------------------------------------------------------------


class TestGraphRecursion:
    def test_cycle_does_not_recurse_forever(self) -> None:
        a = ModuleTrackingRecord(path="/apps/a.py", module_name="apps.a", module=None, imported_by=[], imports=[])
        b = ModuleTrackingRecord(path="/apps/b.py", module_name="apps.b", module=None, imported_by=[], imports=[])
        a.imports.append(b)
        b.imported_by.append(a)
        b.imports.append(a)
        a.imported_by.append(b)

        tracker = _make_tracker()
        imports_fn = tracker._DependencyTracker__build_recursive_list_of_imports_from_node  # type: ignore[attr-defined]
        importers_fn = tracker._DependencyTracker__build_recursive_list_of_importers_of_node  # type: ignore[attr-defined]

        # Would raise RecursionError without a visited guard.
        imports_result = imports_fn(a)
        importers_result = importers_fn(a)
        assert {n.path for n, _ in imports_result} == {"/apps/a.py", "/apps/b.py"}
        assert {n.path for n, _ in importers_result} == {"/apps/a.py", "/apps/b.py"}

    def test_render_graph_handles_cycle(self, monkeypatch) -> None:
        fake_config = MagicMock()
        fake_config.app_suffix = "_apps"
        monkeypatch.setattr(dt, "get_main_config", lambda: fake_config)

        a = ModuleTrackingRecord(path="/apps/a.py", module_name="apps.a", module=None, imported_by=[], imports=[])
        b = ModuleTrackingRecord(path="/apps/b.py", module_name="apps.b", module=None, imported_by=[], imports=[])
        a.imported_by.append(b)
        b.imported_by.append(a)

        tracker = _make_tracker()
        render = tracker._DependencyTracker__render_graph  # type: ignore[attr-defined]
        out = render(a, 0)
        assert "cycle" in out


class TestDeletionCleanup:
    def test_forget_file_removes_record_and_edges(self) -> None:
        tracker = _make_tracker()
        deps = tracker._DependencyTracker__dependencies  # type: ignore[attr-defined]

        a = ModuleTrackingRecord(path="/apps/a.py", module_name="apps.a", module=None, imported_by=[], imports=[])
        b = ModuleTrackingRecord(path="/apps/b.py", module_name="apps.b", module=None, imported_by=[], imports=[])
        a.imports.append(b)
        b.imported_by.append(a)
        deps["/apps/a.py"] = a
        deps["/apps/b.py"] = b

        forget = tracker._DependencyTracker__forget_file  # type: ignore[attr-defined]
        forget("/apps/a.py")

        assert "/apps/a.py" not in deps
        assert b.imported_by == [], "stale reverse edge must be pruned on deletion"

    def test_forget_missing_file_is_noop(self) -> None:
        tracker = _make_tracker()
        forget = tracker._DependencyTracker__forget_file  # type: ignore[attr-defined]
        forget("/apps/missing.py")  # must not raise


# --------------------------------------------------------------------------
# Notify hands the coroutine to the loop; pipeline serialized
# --------------------------------------------------------------------------


class TestThreadSafeNotify:
    async def test_notify_from_other_thread_runs_on_loop(self) -> None:
        loop = asyncio.get_running_loop()
        tracker = DependencyTracker.__new__(DependencyTracker)
        tracker._DependencyTracker__current_event_loop = loop  # type: ignore[attr-defined]

        ran = asyncio.Event()
        seen: dict[str, object] = {}

        async def fake_process(filepath: str, *, is_deletion: bool) -> None:
            seen["filepath"] = filepath
            seen["is_deletion"] = is_deletion
            seen["thread"] = threading.current_thread()
            loop.call_soon_threadsafe(ran.set)

        tracker.process_file_changed = fake_process  # type: ignore[method-assign,assignment]
        notify = tracker._DependencyTracker__notify_file_changed  # type: ignore[attr-defined]

        def worker() -> None:
            notify("/apps/x_apps.py", is_deletion=False)

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()

        await asyncio.wait_for(ran.wait(), timeout=2.0)
        assert seen["filepath"] == "/apps/x_apps.py"
        assert seen["is_deletion"] is False
        assert seen["thread"] is threading.main_thread()

    async def test_reload_pipeline_is_serialized(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from domovoy.core.configuration import ReloadHistoryConfig  # noqa: PLC0415

        fake_config = MagicMock()
        fake_config.reload_history = ReloadHistoryConfig(notify_on_regression=False)
        monkeypatch.setattr(dt, "get_main_config", lambda: fake_config)

        tracker = DependencyTracker.__new__(DependencyTracker)
        tracker._DependencyTracker__current_event_loop = asyncio.get_running_loop()  # type: ignore[attr-defined]
        tracker._DependencyTracker__reload_lock = asyncio.Lock()  # type: ignore[attr-defined]

        # Reload history wraps the pipeline in reload-event bookkeeping, which reads
        # from the engine registry. Stub the registry and the files-to-unload
        # calc so this test stays focused on serialization.
        engine = MagicMock()
        engine.get_app_names_for_files.return_value = []
        engine.get_app_statuses.return_value = {}
        engine.next_reload_id.return_value = 1
        engine.record_reload_event = MagicMock()
        engine.wait_for_pending_registrations = AsyncMock()
        tracker._DependencyTracker__app_registry = engine  # type: ignore[attr-defined]
        tracker._DependencyTracker__get_files_to_unload = lambda _p: []  # type: ignore[attr-defined]

        active = 0
        max_active = 0

        async def fake_unload(path: str) -> None:
            nonlocal active, max_active
            del path
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.05)
            active -= 1

        def fake_forget(path: str) -> None:
            del path

        tracker.unload_from_app_registry = fake_unload  # type: ignore[method-assign,assignment]
        tracker._DependencyTracker__forget_file = fake_forget  # type: ignore[attr-defined]

        await asyncio.gather(
            tracker.process_file_changed("/apps/a_apps.py", is_deletion=True),
            tracker.process_file_changed("/apps/b_apps.py", is_deletion=True),
            tracker.process_file_changed("/apps/c_apps.py", is_deletion=True),
        )

        assert max_active == 1, "reload pipelines must be serialized by the reload lock"


# --------------------------------------------------------------------------
# deepreload resets its process-wide state after each reload
# --------------------------------------------------------------------------


class TestDeepreloadStateReset:
    def test_only_reload_reset_after_reload(self, tmp_path, monkeypatch) -> None:
        pkg_dir = tmp_path / "reloadpkg"
        pkg_dir.mkdir()
        (pkg_dir / "__init__.py").write_text("")
        (pkg_dir / "mod.py").write_text("VALUE = 1\n")
        monkeypatch.syspath_prepend(str(tmp_path))

        mod = importlib.import_module("reloadpkg.mod")
        try:
            deepreload.reload(mod, ["reloadpkg.mod"])
        finally:
            sys.modules.pop("reloadpkg.mod", None)
            sys.modules.pop("reloadpkg", None)

        assert deepreload.only_reload == []
        assert deepreload.found_now == {}
        assert deepreload.modules_reloading == {}

    def test_only_reload_reset_even_when_reload_raises(self) -> None:
        # A bare module with no spec makes importlib.reload raise; the finally
        # must still reset the reload-scoped globals.
        mod = types.ModuleType("reload_no_spec")
        sys.modules["reload_no_spec"] = mod
        try:
            with pytest.raises(Exception):  # noqa: B017, PT011
                deepreload.reload(mod, ["reload_no_spec"])
        finally:
            sys.modules.pop("reload_no_spec", None)

        assert deepreload.only_reload == []
        assert deepreload.found_now == {}
        assert deepreload.modules_reloading == {}

    def test_reload_lock_exists(self) -> None:
        assert isinstance(deepreload._reload_lock, type(threading.RLock()))


# --------------------------------------------------------------------------
# Secrets watcher reacts to atomic-rename saves
# --------------------------------------------------------------------------


class TestSecretsWatcherAtomicRename:
    def test_on_moved_triggers_reload(self, tmp_path) -> None:
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: original")
        vault = SecretsVault(str(secrets_file))
        vault.load()

        handler = _SecretsFileHandler(str(secrets_file), vault)
        secrets_file.write_text("key: moved")
        handler.on_moved(FileMovedEvent(str(tmp_path / "tmpXXX"), str(secrets_file)))
        time.sleep(0.9)
        assert vault.get("key") == "moved"

    def test_on_created_triggers_reload(self, tmp_path) -> None:
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: original")
        vault = SecretsVault(str(secrets_file))
        vault.load()

        handler = _SecretsFileHandler(str(secrets_file), vault)
        secrets_file.write_text("key: created")
        handler.on_created(FileCreatedEvent(str(secrets_file)))
        time.sleep(0.9)
        assert vault.get("key") == "created"

    def test_unrelated_file_ignored(self, tmp_path) -> None:
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: original")
        vault = SecretsVault(str(secrets_file))
        vault.load()

        handler = _SecretsFileHandler(str(secrets_file), vault)
        handler.on_modified(FileModifiedEvent(str(tmp_path / "other.yml")))
        time.sleep(0.7)
        assert vault.get("key") == "original"


# --------------------------------------------------------------------------
# Secrets watcher stop cancels pending debounce timer
# --------------------------------------------------------------------------


class TestSecretsWatcherStop:
    def test_stop_cancels_pending_reload(self, tmp_path) -> None:
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: original")
        vault = SecretsVault(str(secrets_file))
        vault.load()

        handler = _SecretsFileHandler(str(secrets_file), vault)
        secrets_file.write_text("key: updated")
        handler.on_modified(FileModifiedEvent(str(secrets_file)))
        handler.stop()
        time.sleep(0.9)
        assert vault.get("key") == "original", "pending reload must be cancelled by stop()"

    def test_watcher_stop_lifecycle(self, tmp_path) -> None:
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: value")
        vault = SecretsVault(str(secrets_file))
        vault.load()

        watcher = SecretsFileWatcher(str(secrets_file), vault)
        watcher.start()
        watcher.stop()
        watcher.stop()  # idempotent, must not raise
