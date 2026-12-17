from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import datetime
import importlib
import importlib.util
import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from importlab import environment
from importlab.graph import ImportGraph
from watchdog.observers import Observer

from domovoy.core.configuration import get_main_config
from domovoy.core.dependency_tracking.file_watcher import ReloadPythonFileWatcher
from domovoy.core.engine.engine import AppEngine
from domovoy.core.errors import DomovoyAsyncError
from domovoy.core.logging import get_logger
from domovoy.core.reload_history import (
    AppReloadOutcome,
    AppReloadStatus,
    ReloadEvent,
    ReloadOutcome,
    ReloadTrigger,
    first_error_line,
)

from .deepreload import reload as deepreload

_logcore = get_logger(__name__)
_logcore_ignore_paths = get_logger(f"{__name__}.ignore")

# Upper bound on waiting for a reload's apps to finish starting.
_REGISTRATION_WAIT_SECONDS = 60.0


@dataclass
class ReloadResult:
    """Outcome of a single reload-on-demand call.

    Structurally satisfies ``core.services.service.ReloadResult``. ``event`` is
    the recorded ``ReloadEvent`` when the reload ran, or ``None`` if the target
    could not be resolved to a file.
    """

    success: bool
    message: str
    event: ReloadEvent | None = None


@dataclass
class _ModuleReloadOutcome:
    """Internal accumulator for a module (re)load pass.

    ``modules`` is the list of module names successfully (re)loaded; ``error`` is
    the first import/syntax failure encountered (which aborts the pass and leaves
    the old code running).
    """

    modules: list[str]
    error: BaseException | None = None


@dataclass
class ModuleTrackingRecord:
    path: str
    module_name: str
    module: ModuleType | None
    imported_by: list[ModuleTrackingRecord]
    imports: list[ModuleTrackingRecord]
    is_app_file: bool = False

    def __repr__(self) -> str:
        return self.__str__()

    def __str__(self) -> str:
        return f"MTR({self.module_name})"


class DependencyTracker:
    __dependencies: dict[str, ModuleTrackingRecord]
    __current_event_loop: asyncio.AbstractEventLoop

    def __init__(self, app_path: str, app_registry: AppEngine) -> None:
        self.__dependencies = {}
        # Normalize the app path (and keep a trailing-separator variant for
        # containment checks) so sibling directories that merely share the path
        # as a string prefix are not treated as being inside the apps tree.
        self.__app_path = app_path
        self.__app_path_prefix = os.path.normpath(app_path) + os.sep
        self.__app_package = Path(os.path.normpath(app_path)).name

        self.__app_registry = app_registry
        self.__current_event_loop = asyncio.get_running_loop()
        # Serializes reload pipelines: a multi-file save fires several debounce
        # timers within one window, and interleaving their unload/reload phases
        # corrupts the shared dependency graph and app registry.
        self.__reload_lock = asyncio.Lock()
        self.__event_handler: ReloadPythonFileWatcher | None = None
        # Expose reload-on-demand to the engine (and thence to
        # GraphQL/MCP) so API-triggered reloads reuse this exact code path.
        self.__app_registry.set_reload_on_demand_callable(self.reload_on_demand)

    async def start(self) -> None:
        _logcore.info(
            "Starting DependencyTracker for {app_path} with {app_registry}",
            app_path=self.__app_path,
            app_registry=self.__app_registry,
        )

        for root, _, files in os.walk(self.__app_path):
            for file in files:
                if file.endswith(f"{get_main_config().app_suffix}.py"):
                    path = f"{root}/{file}"
                    self.load_or_reload_filepath(path)
                    # Imports run on the loop. Yield between files so loading
                    # ~100 app files is many short slices, not one multi-second
                    # stall during which the live HA socket is not read.
                    await asyncio.sleep(0)

        _logcore.info(
            "Initializing FileWatcher for {app_path}",
            app_path=self.__app_path,
        )
        self.__event_handler = ReloadPythonFileWatcher(self.__notify_file_changed)
        self.__observer = Observer()
        self.__observer.schedule(self.__event_handler, self.__app_path, recursive=True)
        self.__observer.start()

    def stop(self) -> None:
        _logcore.info("Stopping Dependency Tracker")
        # Cancel pending debounce timers before stopping the observer so a timer
        # cannot schedule a reload against a tearing-down engine/loop.
        if self.__event_handler is not None:
            self.__event_handler.stop()
        self.__observer.stop()
        self.__observer.join()

    async def process_file_changed(
        self,
        filepath: str,
        *,
        is_deletion: bool,
        trigger: ReloadTrigger | None = None,
    ) -> ReloadEvent:
        if not is_deletion:
            _logcore.info(
                "File Changed: {filepath}",
                filepath=filepath,
            )
        else:
            _logcore.info(
                "File Deleted: {filepath}",
                filepath=filepath,
            )

        if trigger is None:
            trigger = ReloadTrigger.FILE_DELETION if is_deletion else ReloadTrigger.FILE_CHANGE

        if filepath.endswith(".ignore.py"):
            _logcore.warning(
                "Ignoring {filepath} because it ends in .ignore.py",
                filepath=filepath,
            )
            return self.__build_and_record_reload_event(
                trigger=trigger,
                trigger_files=[filepath],
                affected_app_names=[],
                statuses_before={},
                module_outcome=_ModuleReloadOutcome(modules=[]),
                outcome=ReloadOutcome.NOOP,
                started_at=time.perf_counter(),
                start_dt=datetime.datetime.now(datetime.UTC),
            )

        started_at = time.perf_counter()
        start_dt = datetime.datetime.now(datetime.UTC)

        # Serialize the whole unload+reload pipeline. Without this, two file
        # changes within one debounce window interleave at the unload await and
        # mutate the shared dependency graph and app registry concurrently.
        async with self.__reload_lock:
            # Capture which apps this change is about to affect (and their
            # statuses) BEFORE termination removes them from the registry — this
            # is what makes the "was RUNNING, now FAILED" regression signal and
            # the terminated-app list possible.
            files_to_unload = self.__get_files_to_unload(filepath)
            affected_app_names = self.__app_registry.get_app_names_for_files(files_to_unload)
            statuses_before = self.__app_registry.get_app_statuses(affected_app_names)

            try:
                await self.unload_from_app_registry(filepath)
            except Exception as e:
                _logcore.exception(
                    "Error during app unload for {filepath}, proceeding with reload",
                    e,
                    filepath=filepath,
                )

            module_outcome: _ModuleReloadOutcome
            if not is_deletion:
                module_outcome = self.load_or_reload_filepath(filepath)
                # register_app() only schedules each app's start; wait for
                # those starts so the outcome sees the restarted apps instead
                # of reporting them as gone.
                # Bounded so one app hanging in initialize() cannot wedge the
                # reload lock; it is reported as still starting.
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(_REGISTRATION_WAIT_SECONDS):
                        await self.__app_registry.wait_for_pending_registrations()
            else:
                self.__forget_file(filepath)
                module_outcome = _ModuleReloadOutcome(modules=[])

            # A module import/syntax failure means the modules were NOT reloaded
            # and the apps kept running their previous code. Everything else is
            # OK / PARTIAL and is derived below from the post-reload app statuses.
            outcome = ReloadOutcome.ABORTED if module_outcome.error is not None else None

            return self.__build_and_record_reload_event(
                trigger=trigger,
                trigger_files=[filepath],
                affected_app_names=affected_app_names,
                statuses_before=statuses_before,
                module_outcome=module_outcome,
                outcome=outcome,
                started_at=started_at,
                start_dt=start_dt,
            )

    def __build_and_record_reload_event(
        self,
        *,
        trigger: ReloadTrigger,
        trigger_files: list[str],
        affected_app_names: list[str],
        statuses_before: dict[str, str | None],
        module_outcome: _ModuleReloadOutcome,
        outcome: ReloadOutcome | None,
        started_at: float,
        start_dt: datetime.datetime,
    ) -> ReloadEvent:
        """Assemble, record, and return a ReloadEvent for one reload cascade."""
        error_max = get_main_config().reload_history.error_line_max_chars
        statuses_after = self.__app_registry.get_app_statuses(affected_app_names)

        app_outcomes: list[AppReloadOutcome] = []
        any_failed = False
        for name in affected_app_names:
            after = statuses_after.get(name)
            if after is None:
                status = AppReloadStatus.REMOVED
            elif after == str(AppReloadStatus.FAILED) or after == "failed":
                status = AppReloadStatus.FAILED
                any_failed = True
            else:
                status = AppReloadStatus.RUNNING

            error_line = None
            if status == AppReloadStatus.FAILED:
                error_line = self.__app_registry.get_last_error_line(name)
            app_outcomes.append(
                AppReloadOutcome(
                    app_name=name,
                    status=status,
                    status_before=statuses_before.get(name),
                    first_error_line=error_line,
                ),
            )

        old_code_still_running = module_outcome.error is not None
        first_error = None
        if module_outcome.error is not None:
            first_error = first_error_line(module_outcome.error, error_max)

        if outcome is None:
            if not affected_app_names and not module_outcome.modules:
                outcome = ReloadOutcome.NOOP
            elif any_failed:
                outcome = ReloadOutcome.PARTIAL
            else:
                outcome = ReloadOutcome.OK

        duration_ms = (time.perf_counter() - started_at) * 1000.0

        event = ReloadEvent(
            reload_id=self.__app_registry.next_reload_id(),
            timestamp=start_dt,
            trigger=trigger,
            trigger_files=trigger_files,
            modules_reloaded=module_outcome.modules,
            apps_terminated=affected_app_names,
            apps_started=[o.app_name for o in app_outcomes if o.status == AppReloadStatus.RUNNING],
            app_outcomes=app_outcomes,
            outcome=outcome,
            old_code_still_running=old_code_still_running,
            first_error_line=first_error,
            duration_ms=duration_ms,
        )
        self.__app_registry.record_reload_event(event)
        return event

    async def reload_on_demand(self, target: str) -> ReloadResult:
        """Reload a file path or app name through the file-watch code path.

        ``target`` is resolved to a file path (an app name maps to its
        registered ``filepath``); the reload then routes through the identical
        ``process_file_changed`` cascade used by the watchdog, so on-demand and
        file-triggered reloads behave identically.
        """
        filepath = self.__resolve_reload_target(target)
        if filepath is None:
            return ReloadResult(
                success=False,
                message=f"Could not resolve {target!r} to an app file or path under the apps directory",
                event=None,
            )

        _logcore.info("On-demand reload requested for {target} -> {filepath}", target=target, filepath=filepath)
        try:
            event = await self.process_file_changed(
                filepath,
                is_deletion=False,
                trigger=ReloadTrigger.ON_DEMAND,
            )
        except Exception as e:
            return ReloadResult(success=False, message=f"Reload of {filepath} raised: {e}", event=None)

        success = event.outcome in (ReloadOutcome.OK, ReloadOutcome.NOOP)
        return ReloadResult(success=success, message=event.summary_line(), event=event)

    def __resolve_reload_target(self, target: str) -> str | None:
        """Map an app name or file path to a reloadable file path, or None."""
        # An existing path inside the apps tree is used directly.
        if os.path.sep in target or target.endswith(".py"):
            normalized = os.path.normpath(target)
            if self.__is_inside_app_path(normalized) and Path(normalized).is_file():
                return normalized
            # Fall through: maybe it was actually an app name containing a dot.

        # Otherwise treat it as an app name and look up its registered filepath.
        apps = self.__app_registry.get_app_registrations_by_name()
        registration = apps.get(target)
        if registration is not None:
            return registration.app_path
        return None

    async def unload_from_app_registry(self, path: str) -> None:
        files_to_unload = self.__get_files_to_unload(path)

        _logcore.trace(
            "Calling App Registry to unload modules due to File change: {path} - {files_to_unload}",
            path=path,
            files_to_unload=files_to_unload,
        )
        await self.__app_registry.terminate_app_from_files(files_to_unload)

    def load_or_reload_filepath(self, path: str) -> _ModuleReloadOutcome:
        _logcore.trace(
            "Preparing to (re)load: {path} with {app_path}",
            path=path,
            app_path=self.__app_path,
        )

        _logcore.trace("Building Import Graph for File")
        import_graph = ImportGraph.create(
            environment.Environment(
                environment.path_from_pythonpath(""),
                (sys.version_info.major, sys.version_info.minor),
            ),
            [path],
            trim=True,
        )

        _logcore.trace(
            "Detected Dependencies for {path}: {deps}",
            path=path,
            deps=import_graph.sorted_source_files(),
        )

        _logcore.trace("Filtering dependencies to tracked files only")
        for node, deps in import_graph.deps_list():
            current_module_path = import_graph.format(node)
            if not self.__is_inside_app_path(current_module_path):
                _logcore_ignore_paths.trace(
                    "Ignoring path: {current_module_path}. It is outside apps director",
                    current_module_path=current_module_path,
                )
                continue

            _logcore.trace(
                "Should Import path: {current_module_path}",
                current_module_path=current_module_path,
            )

            current_mtr = self.__get_module_tracking_record(current_module_path)

            for imp in current_mtr.imports:
                _logcore.trace(
                    "Removing {imp} as being imported by {current_mtr}",
                    imp=imp,
                    current_mtr=current_mtr,
                )
                imp.imported_by.remove(current_mtr)

            current_mtr.imports = []

            final_deps: list[str] = [import_graph.format(x) for x in (deps or [])]
            final_deps = [x for x in final_deps if self.__is_inside_app_path(x)]

            _logcore.trace("Identified dependencies: {final_deps}", final_deps=final_deps)

            if final_deps:
                for dep in final_deps:
                    dep_mtr = self.__get_module_tracking_record(dep)
                    dep_mtr.imported_by.append(current_mtr)
                    current_mtr.imports.append(dep_mtr)

        root = self.__get_module_tracking_record(path)

        nodes_to_load = self.__build_recursive_list_of_imports_from_node(root)
        nodes_to_reload = self.__build_recursive_list_of_importers_of_node(root)

        if _logcore.getEffectiveLevel() < logging.DEBUG:
            _logcore.trace(
                "Depdency Graph: {graph}",
                graph=self.render_dependency_graph(),
            )

        if not any(x[0].module_name.endswith(get_main_config().app_suffix) for x in nodes_to_load + nodes_to_reload):
            _logcore.warning(
                "The dependency tree does not include an _apps file. Not reloading any modules",
            )
            return _ModuleReloadOutcome(modules=[])

        nodes_to_load = self.__clean_and_rank(nodes_to_load)
        nodes_to_reload = self.__clean_and_rank(nodes_to_reload)

        if root.module is not None:
            nodes_to_load.remove(root)
        else:
            nodes_to_reload.remove(root)

        result = _ModuleReloadOutcome(modules=[])
        self.__load_nodes(nodes_to_load, result)
        # If loading aborted (import/syntax error), do not proceed to reload —
        # the app modules kept their previous code and the reload is aborted.
        if result.error is None:
            self.__reload_nodes(nodes_to_reload, result)
        return result

    def __is_inside_app_path(self, path: str) -> bool:
        # Compare against the normalized path with a trailing separator so
        # "/srv/u/apps2/x.py" is not treated as inside "/srv/u/apps".
        normalized = os.path.normpath(path)
        return normalized == os.path.normpath(self.__app_path) or normalized.startswith(self.__app_path_prefix)

    def render_dependency_graph(self) -> str:
        buffer = ""
        terminal_nodes = self.__get_terminal_nodes()
        for n in terminal_nodes:
            buffer += self.__render_graph(n, 0) + "\n"

        return buffer

    def __clean_and_rank(
        self,
        nodes: list[tuple[ModuleTrackingRecord, int]],
    ) -> list[ModuleTrackingRecord]:
        sorted_nodes = sorted(nodes, key=lambda x: x[1], reverse=True)

        s = []
        for n_tuple in sorted_nodes:
            if n_tuple[0] not in s:
                s.insert(0, n_tuple[0])

        return s

    def __render_graph(self, node: ModuleTrackingRecord, depth: int, visited: set[str] | None = None) -> str:
        if visited is None:
            visited = set()
        if node.path in visited:
            return " " * (depth * 2) + node.path + " (cycle)\n"
        visited.add(node.path)

        prefix = " " * (depth * 2)

        if node.module_name.endswith(get_main_config().app_suffix):
            prefix += "* "

        buffer = prefix + node.path + "\n"

        for dependent in node.imported_by:
            buffer += self.__render_graph(dependent, depth + 1, visited)

        return buffer

    def __get_terminal_nodes(self) -> list[ModuleTrackingRecord]:
        return [x for x in self.__dependencies.values() if not x.imports]

    def __build_recursive_list_of_imports_from_node(
        self,
        node: ModuleTrackingRecord,
        depth: int = 0,
        visited: set[str] | None = None,
    ) -> list[tuple[ModuleTrackingRecord, int]]:
        # Guard against cycles: the persistent, incrementally patched adjacency
        # can retain a stale edge that forms a loop across reloads, which would
        # otherwise recurse until RecursionError.
        if visited is None:
            visited = set()
        if node.path in visited:
            return []
        visited.add(node.path)

        nodes = [(node, depth)]

        for imp in node.imports:
            importers = self.__build_recursive_list_of_imports_from_node(
                imp,
                depth=depth + 1,
                visited=visited,
            )
            _logcore.trace(
                "Dependencies of {node}: {importers}",
                node=node,
                importers=importers,
            )
            nodes = importers + nodes

        return nodes

    def __build_recursive_list_of_importers_of_node(
        self,
        node: ModuleTrackingRecord,
        depth: int = 0,
        visited: set[str] | None = None,
    ) -> list[tuple[ModuleTrackingRecord, int]]:
        if visited is None:
            visited = set()
        if node.path in visited:
            return []
        visited.add(node.path)

        nodes = [(node, depth)]

        for imp in node.imported_by:
            importers = self.__build_recursive_list_of_importers_of_node(
                imp,
                depth=depth + 1,
                visited=visited,
            )
            _logcore.trace(
                "Importers of {node}: {importers}",
                node=node,
                importers=importers,
            )
            nodes = nodes + importers

        return nodes

    def __load_nodes(self, nodes: list[ModuleTrackingRecord], result: _ModuleReloadOutcome) -> None:
        _logcore.trace("Attempting to Load Modules: {nodes}", nodes=nodes)

        try:
            importlib.invalidate_caches()
            for node in nodes:
                try:
                    if node.module is None:
                        _logcore.info(
                            "Loading Module: {module_name}",
                            module_name=node.module_name,
                        )
                        node.module = importlib.import_module(node.module_name)
                        result.modules.append(node.module_name)
                # A SyntaxError (or any import-time exception) means the new code
                # never loaded: the app keeps running its PREVIOUS code. Capture
                # the error and abort — this is the "old code still running"
                # signal that reload history surfaces.
                except Exception as e:
                    _logcore.exception(
                        "Error while importing module {module_name} ({path})",
                        e,
                        module_name=node.module_name,
                        path=node.path,
                    )
                    result.error = e
                    return

        except Exception as e:
            _logcore.exception("Error while importing modules", e)
            result.error = e

    def __reload_nodes(self, nodes: list[ModuleTrackingRecord], result: _ModuleReloadOutcome) -> None:
        _logcore.trace("Reloading Modules: {nodes}", nodes=nodes)

        try:
            importlib.invalidate_caches()
            for node in nodes:
                try:
                    if node.module is not None:
                        _logcore.info(
                            "Reloading Module: {module_name}",
                            module_name=node.module_name,
                        )

                        node.module = deepreload(
                            node.module,
                            [n.module_name for n in nodes],
                        )
                        result.modules.append(node.module_name)

                # As in __load_nodes: any failure here (syntax or import-time)
                # aborts the reload and leaves the previous code running.
                except Exception as e:
                    _logcore.exception(
                        "Error while importing module {module_name} ({path})",
                        e,
                        module_name=node.module_name,
                        path=node.path,
                    )
                    result.error = e
                    return

        except Exception as e:
            _logcore.exception("Error while importing modules", e)
            result.error = e

    def __get_module_tracking_record(self, module_fs_path: str) -> ModuleTrackingRecord:
        if module_fs_path not in self.__dependencies:
            is_app_file = False
            module_name = module_fs_path.removeprefix(self.__app_path)
            if module_name.endswith(f"{get_main_config().app_suffix}.py"):
                is_app_file = True
                module_name = (
                    module_name.removesuffix(f"{get_main_config().app_suffix}.py") + get_main_config().app_suffix
                )
            module_name = (
                self.__app_package + "." + (module_name.replace("/", ".").removeprefix(".").removesuffix(".py"))
            )

            self.__dependencies[module_fs_path] = ModuleTrackingRecord(
                path=module_fs_path,
                module_name=module_name,
                module=None,
                imported_by=[],
                imports=[],
                is_app_file=is_app_file,
            )

        return self.__dependencies[module_fs_path]

    def __forget_file(self, path: str) -> None:
        """Drop a deleted file's tracking record, its graph edges, and its module.

        Without this a deleted/renamed file's ``ModuleTrackingRecord`` (and its
        stale edges) linger forever, keep participating in unload/reload set
        computation, and can leave a stale entry in ``sys.modules``.
        """
        record = self.__dependencies.pop(path, None)
        if record is None:
            return

        for imp in record.imports:
            if record in imp.imported_by:
                imp.imported_by.remove(record)
        for importer in record.imported_by:
            if record in importer.imports:
                importer.imports.remove(record)

        if record.module_name in sys.modules:
            del sys.modules[record.module_name]

        _logcore.trace(
            "Removed tracking record for deleted file {path} ({module_name})",
            path=path,
            module_name=record.module_name,
        )

    def __get_files_to_unload(self, path: str) -> list[str]:
        _logcore.trace("Calculating files to unload for {path}", path=path)
        node: ModuleTrackingRecord = self.__get_module_tracking_record(path)
        nodes = self.__build_recursive_list_of_importers_of_node(node)
        files_to_unload = [x[0].path for x in nodes]
        _logcore.trace("Files to unload: {files}", files=files_to_unload)
        return files_to_unload

    def __notify_file_changed(self, filepath: str, *, is_deletion: bool) -> None:
        if self.__current_event_loop is None:
            raise DomovoyAsyncError(
                "Code is not running inside an AsyncIO Event Loop",
            )

        # This runs on a watchdog/debounce-timer thread, not the event loop.
        # asyncio.AbstractEventLoop.create_task is not thread-safe and does not
        # wake the loop's selector; run_coroutine_threadsafe hands the coroutine
        # to the loop correctly and returns a concurrent.futures.Future whose
        # exceptions we drain via a done-callback (otherwise a reload error
        # surfaces only as a GC-time "exception never retrieved").
        future = asyncio.run_coroutine_threadsafe(
            self.process_file_changed(filepath, is_deletion=is_deletion),
            self.__current_event_loop,
        )
        future.add_done_callback(self.__report_reload_result)

    def __report_reload_result(self, future: concurrent.futures.Future[ReloadEvent]) -> None:
        if future.cancelled():
            return
        exc = future.exception()
        if exc is not None:
            _logcore.exception("Unhandled error while processing file change", exc)
