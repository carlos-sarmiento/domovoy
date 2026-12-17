"""Hot-reload event recording + reload-on-demand.

These tests drive ``DependencyTracker.process_file_changed`` and
``reload_on_demand`` against a fake engine, stubbing only the module-load and
app-unload steps so the ReloadEvent assembly, old-code-still-running detection,
regression detection, and file-vs-on-demand parity are covered end to end.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from domovoy.core.dependency_tracking.dependency_tracker import (
    DependencyTracker,
    _ModuleReloadOutcome,
)
from domovoy.core.reload_history import (
    AppReloadStatus,
    ReloadEvent,
    ReloadHistory,
    ReloadOutcome,
    ReloadTrigger,
    first_error_line,
)

APP_PATH = "/apps"


class _FakeRegistration:
    def __init__(self, app_name: str, app_path: str) -> None:
        self.app_name = app_name
        self.app_path = app_path


class _FakeEngine:
    """Minimal stand-in for AppEngine exposing the reload-observation API."""

    def __init__(self) -> None:
        self.history = ReloadHistory(maxlen=10)
        self._counter = 0
        self.recorded: list[ReloadEvent] = []
        # app_name -> (status_before, status_after, file)
        self.statuses_before: dict[str, str | None] = {}
        self.statuses_after: dict[str, str | None] = {}
        self.app_names_for_files: list[str] = []
        self.files_to_unload: list[str] = []
        self.registrations: dict[str, _FakeRegistration] = {}
        self.error_lines: dict[str, str | None] = {}
        self.terminated_files: list[list[str]] = []
        self.reload_callable = None

    # -- wiring the tracker uses at construction --
    def set_reload_on_demand_callable(self, fn: Any) -> None:
        self.reload_callable = fn

    # -- observation API --
    def next_reload_id(self) -> int:
        self._counter += 1
        return self._counter

    def get_app_names_for_files(self, paths: list[str]) -> list[str]:
        return list(self.app_names_for_files)

    def get_app_statuses(self, app_names: list[str]) -> dict[str, str | None]:
        # First call (before) uses statuses_before; subsequent (after) uses after.
        # We disambiguate by a flag set during the reload run.
        source = self.statuses_after if self._after_phase else self.statuses_before
        return {name: source.get(name) for name in app_names}

    _after_phase = False

    def get_last_error_line(self, app_name: str) -> str | None:
        return self.error_lines.get(app_name)

    async def wait_for_pending_registrations(self) -> None:
        pass

    def record_reload_event(self, event: ReloadEvent) -> None:
        self.history.append(event)
        self.recorded.append(event)

    def get_reload_history(self, limit: int | None = None) -> list[ReloadEvent]:
        return self.history.recent(limit)

    def get_app_registrations_by_name(self) -> dict[str, _FakeRegistration]:
        return dict(self.registrations)

    async def terminate_app_from_files(self, files: list[str]) -> None:
        self.terminated_files.append(list(files))
        # Once termination happens, subsequent status snapshots are the "after".
        self._after_phase = True


def _make_tracker(engine: _FakeEngine, app_path: str = APP_PATH) -> DependencyTracker:
    tracker = DependencyTracker.__new__(DependencyTracker)
    tracker._DependencyTracker__dependencies = {}  # type: ignore[attr-defined]
    tracker._DependencyTracker__app_path = app_path  # type: ignore[attr-defined]
    tracker._DependencyTracker__app_path_prefix = os.path.normpath(app_path) + os.sep  # type: ignore[attr-defined]
    tracker._DependencyTracker__app_package = Path(app_path).name  # type: ignore[attr-defined]
    tracker._DependencyTracker__app_registry = engine  # type: ignore[attr-defined]
    import asyncio  # noqa: PLC0415

    tracker._DependencyTracker__reload_lock = asyncio.Lock()  # type: ignore[attr-defined]
    return tracker


def _stub_files_to_unload(tracker: DependencyTracker, engine: _FakeEngine) -> None:
    # Replace the graph-based files-to-unload calc with the fixture value.
    tracker._DependencyTracker__get_files_to_unload = (  # type: ignore[attr-defined]
        lambda _path: list(engine.files_to_unload)
    )


# --------------------------------------------------------------------------
# ReloadEvent / history unit behaviour
# --------------------------------------------------------------------------


def test_first_error_line_collapses_and_truncates() -> None:
    exc = ValueError("boom\nsecond line")
    assert first_error_line(exc) == "ValueError: boom"
    long = ValueError("x" * 5000)
    line = first_error_line(long, max_chars=50)
    assert len(line) <= 50
    assert line.startswith("ValueError: xxx")


def test_reload_event_to_dict_is_json_serializable() -> None:
    import datetime  # noqa: PLC0415
    import json  # noqa: PLC0415

    from domovoy.core.reload_history import AppReloadOutcome  # noqa: PLC0415

    event = ReloadEvent(
        reload_id=1,
        timestamp=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        trigger=ReloadTrigger.FILE_CHANGE,
        trigger_files=["/apps/a_apps.py"],
        modules_reloaded=["apps.a_apps"],
        apps_terminated=["a"],
        apps_started=["a"],
        app_outcomes=[
            AppReloadOutcome(app_name="a", status=AppReloadStatus.RUNNING, status_before="running"),
        ],
        outcome=ReloadOutcome.OK,
    )
    payload = json.dumps(event.to_dict())
    assert "a_apps.py" in payload
    assert '"outcome": "ok"' in payload


def test_history_is_bounded_and_newest_first() -> None:
    import datetime  # noqa: PLC0415

    history = ReloadHistory(maxlen=2)
    for i in range(3):
        history.append(
            ReloadEvent(
                reload_id=i,
                timestamp=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
                trigger=ReloadTrigger.FILE_CHANGE,
            ),
        )
    recent = history.recent()
    assert [e.reload_id for e in recent] == [2, 1]
    latest = history.latest()
    assert latest is not None
    assert latest.reload_id == 2


# --------------------------------------------------------------------------
# process_file_changed cascade
# --------------------------------------------------------------------------


async def _run_change(
    engine: _FakeEngine,
    *,
    module_outcome: _ModuleReloadOutcome,
    is_deletion: bool = False,
    trigger: ReloadTrigger | None = None,
) -> ReloadEvent:
    tracker = _make_tracker(engine)
    _stub_files_to_unload(tracker, engine)
    with patch.object(
        DependencyTracker,
        "load_or_reload_filepath",
        return_value=module_outcome,
    ):
        return await tracker.process_file_changed(
            "/apps/a_apps.py",
            is_deletion=is_deletion,
            trigger=trigger,
        )


async def test_reload_success_records_ok_event() -> None:
    engine = _FakeEngine()
    engine.files_to_unload = ["/apps/a_apps.py"]
    engine.app_names_for_files = ["a"]
    engine.statuses_before = {"a": "running"}
    engine.statuses_after = {"a": "running"}

    event = await _run_change(engine, module_outcome=_ModuleReloadOutcome(modules=["apps.a_apps"]))

    assert event.outcome == ReloadOutcome.OK
    assert event.old_code_still_running is False
    assert event.apps_started == ["a"]
    assert event.modules_reloaded == ["apps.a_apps"]
    assert engine.recorded == [event]
    outcome = event.app_outcomes[0]
    assert outcome.status == AppReloadStatus.RUNNING
    assert outcome.regressed is False


async def test_app_failure_after_reload_marks_partial_and_regression() -> None:
    engine = _FakeEngine()
    engine.files_to_unload = ["/apps/a_apps.py"]
    engine.app_names_for_files = ["a"]
    engine.statuses_before = {"a": "running"}
    engine.statuses_after = {"a": "failed"}
    engine.error_lines = {"a": "ValueError: bad config"}

    event = await _run_change(engine, module_outcome=_ModuleReloadOutcome(modules=["apps.a_apps"]))

    assert event.outcome == ReloadOutcome.PARTIAL
    assert event.old_code_still_running is False
    outcome = event.app_outcomes[0]
    assert outcome.status == AppReloadStatus.FAILED
    assert outcome.regressed is True
    assert outcome.first_error_line == "ValueError: bad config"
    assert event.regressed_apps == [outcome]


async def test_import_failure_sets_old_code_still_running() -> None:
    engine = _FakeEngine()
    engine.files_to_unload = ["/apps/a_apps.py"]
    engine.app_names_for_files = ["a"]
    engine.statuses_before = {"a": "running"}
    # The app never comes back because the module reload aborted.
    engine.statuses_after = {"a": None}

    outcome = _ModuleReloadOutcome(modules=[])
    outcome.error = SyntaxError("invalid syntax (a_apps.py, line 42)")

    event = await _run_change(engine, module_outcome=outcome)

    assert event.outcome == ReloadOutcome.ABORTED
    assert event.old_code_still_running is True
    assert event.first_error_line is not None
    assert event.first_error_line.startswith("SyntaxError")
    assert "PREVIOUS code" in event.summary_line()


async def test_multiple_affected_apps() -> None:
    engine = _FakeEngine()
    engine.files_to_unload = ["/apps/multi_apps.py"]
    engine.app_names_for_files = ["a", "b", "c"]
    engine.statuses_before = {"a": "running", "b": "running", "c": "running"}
    engine.statuses_after = {"a": "running", "b": "failed", "c": "running"}
    engine.error_lines = {"b": "KeyError: 'x'"}

    event = await _run_change(engine, module_outcome=_ModuleReloadOutcome(modules=["apps.multi_apps"]))

    assert event.outcome == ReloadOutcome.PARTIAL
    assert set(event.apps_terminated) == {"a", "b", "c"}
    assert set(event.apps_started) == {"a", "c"}
    assert len(event.failed_apps) == 1
    assert event.failed_apps[0].app_name == "b"
    assert len(event.regressed_apps) == 1


async def test_ignore_py_change_is_noop_event() -> None:
    engine = _FakeEngine()
    tracker = _make_tracker(engine)
    event = await tracker.process_file_changed("/apps/thing.ignore.py", is_deletion=False)
    assert event.outcome == ReloadOutcome.NOOP
    assert engine.recorded == [event]


# --------------------------------------------------------------------------
# reload-on-demand parity
# --------------------------------------------------------------------------


async def test_reload_on_demand_by_app_name_uses_same_path() -> None:
    engine = _FakeEngine()
    engine.files_to_unload = ["/apps/a_apps.py"]
    engine.app_names_for_files = ["a"]
    engine.statuses_before = {"a": "running"}
    engine.statuses_after = {"a": "running"}
    engine.registrations = {"a": _FakeRegistration("a", "/apps/a_apps.py")}

    tracker = _make_tracker(engine)
    _stub_files_to_unload(tracker, engine)

    seen_triggers: list[ReloadTrigger | None] = []
    real_process = tracker.process_file_changed

    async def _spy(filepath: str, *, is_deletion: bool, trigger: ReloadTrigger | None = None) -> ReloadEvent:
        seen_triggers.append(trigger)
        return await real_process(filepath, is_deletion=is_deletion, trigger=trigger)

    with (
        patch.object(DependencyTracker, "load_or_reload_filepath", return_value=_ModuleReloadOutcome(modules=["m"])),
        patch.object(tracker, "process_file_changed", side_effect=_spy),
    ):
        result = await tracker.reload_on_demand("a")

    assert result.success is True
    assert result.event is not None
    assert result.event.trigger == ReloadTrigger.ON_DEMAND
    assert seen_triggers == [ReloadTrigger.ON_DEMAND]


async def test_reload_on_demand_unknown_target_fails_cleanly() -> None:
    engine = _FakeEngine()
    tracker = _make_tracker(engine)
    result = await tracker.reload_on_demand("no_such_app")
    assert result.success is False
    assert result.event is None
    assert "resolve" in result.message


async def test_reload_on_demand_aborted_reports_not_success() -> None:
    engine = _FakeEngine()
    engine.files_to_unload = ["/apps/a_apps.py"]
    engine.app_names_for_files = ["a"]
    engine.statuses_before = {"a": "running"}
    engine.statuses_after = {"a": None}
    engine.registrations = {"a": _FakeRegistration("a", "/apps/a_apps.py")}

    tracker = _make_tracker(engine)
    _stub_files_to_unload(tracker, engine)

    outcome = _ModuleReloadOutcome(modules=[])
    outcome.error = ImportError("cannot import name 'foo'")

    with patch.object(DependencyTracker, "load_or_reload_filepath", return_value=outcome):
        result = await tracker.reload_on_demand("a")

    assert result.success is False
    assert result.event is not None
    assert result.event.outcome == ReloadOutcome.ABORTED
    assert result.event.old_code_still_running is True


# --------------------------------------------------------------------------
# __load_nodes / __reload_nodes failure capture
# --------------------------------------------------------------------------


def test_load_nodes_captures_import_error() -> None:
    engine = _FakeEngine()
    tracker = _make_tracker(engine)
    from domovoy.core.dependency_tracking.dependency_tracker import ModuleTrackingRecord  # noqa: PLC0415

    node = ModuleTrackingRecord(
        path="/apps/a_apps.py",
        module_name="apps.a_apps",
        module=None,
        imported_by=[],
        imports=[],
        is_app_file=True,
    )
    result = _ModuleReloadOutcome(modules=[])
    with patch(
        "domovoy.core.dependency_tracking.dependency_tracker.importlib.import_module",
        side_effect=ImportError("nope"),
    ):
        tracker._DependencyTracker__load_nodes([node], result)  # type: ignore[attr-defined]
    assert isinstance(result.error, ImportError)
    assert result.modules == []


@pytest.fixture(autouse=True)
def _config() -> Any:
    """Provide a main config so error_line_max_chars / notify flags resolve."""
    from domovoy.core.configuration import MainConfig, ReloadHistoryConfig  # noqa: PLC0415

    cfg = MagicMock(spec=MainConfig)
    cfg.reload_history = ReloadHistoryConfig()
    cfg.app_suffix = "_apps"
    with patch("domovoy.core.dependency_tracking.dependency_tracker.get_main_config", return_value=cfg):
        yield cfg


# ---------------------------------------------------------------------------
# A reload waits for the app starts that its import scheduled
# ---------------------------------------------------------------------------


def _engine_with_fake_register(register: Any) -> Any:
    from domovoy.core.engine.engine import AppEngine  # noqa: PLC0415

    engine = AppEngine.__new__(AppEngine)
    engine._AppEngine__pending_registrations = set()  # type: ignore[attr-defined]
    engine.register_app = register  # type: ignore[method-assign]
    return engine


def _schedule(engine: Any, app_name: str) -> None:
    engine.schedule_app_registration(
        app_class=MagicMock(),
        app_name=app_name,
        app_path="/apps/x_apps.py",
        config=None,
        logging_config_name=None,
    )


async def test_wait_for_pending_registrations_waits_for_scheduled_starts() -> None:
    started: list[str] = []

    async def slow_register(**kwargs: Any) -> None:
        await asyncio.sleep(0.05)
        started.append(kwargs["app_name"])

    engine = _engine_with_fake_register(slow_register)
    _schedule(engine, "a")
    _schedule(engine, "b")

    async with asyncio.timeout(5):
        await engine.wait_for_pending_registrations()

    assert sorted(started) == ["a", "b"]


async def test_giving_up_on_the_wait_leaves_the_app_starting() -> None:
    async def hung_register(**_kwargs: Any) -> None:
        await asyncio.sleep(30)

    engine = _engine_with_fake_register(hung_register)
    _schedule(engine, "stuck")

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await engine.wait_for_pending_registrations()

    pending = list(engine._AppEngine__pending_registrations)  # type: ignore[attr-defined]
    assert len(pending) == 1
    assert not pending[0].cancelled(), "the app's start must keep running"
    pending[0].cancel()
