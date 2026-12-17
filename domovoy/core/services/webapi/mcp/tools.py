from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from domovoy.core.app_infra import AppActionResult, AppWrapper
from domovoy.core.logging import parse_log_level
from domovoy.core.logging.ring_buffer_handler import LogEntry
from domovoy.core.mcp_actions import AppActionError
from domovoy.core.reload_history import ReloadEvent
from domovoy.core.services.history import (
    merge_callback_history_with_history,
    merge_logs_with_history,
)
from domovoy.plugins.hass.domains import get_type_instance_for_entity_id
from domovoy.plugins.hass.history import HistoricalState
from domovoy.plugins.servents import ServentsPlugin

if TYPE_CHECKING:
    from domovoy.plugins.hass.core import EntityState, HassCore

# Maximum bytes read from an app source file before truncating.
_APP_SOURCE_SIZE_CAP = 100_000


def _read_app_source(filepath: str, app_path: str | None, app_name: str) -> dict[str, Any]:
    """Read and return app source file contents — runs in a thread executor.

    Separated from the async method so pathlib and file I/O stay off the event
    loop (avoids ruff ASYNC240).
    """
    import pathlib  # noqa: PLC0415  (local import — this function is sync and runs in executor)

    resolved = pathlib.Path(filepath).resolve()

    # Containment check: refuse files outside the app_path when configured.
    if app_path:
        allowed_root = pathlib.Path(app_path).resolve()
        try:
            resolved.relative_to(allowed_root)
        except ValueError:
            return {
                "error": (
                    f"app source file is outside the configured app path ({allowed_root}); refusing to serve {resolved}"
                ),
            }

    if not resolved.exists():
        return {"error": f"source file not found on disk: {resolved}"}
    if not resolved.is_file():
        return {"error": f"source path is not a regular file: {resolved}"}

    with resolved.open("rb") as fh:
        raw = fh.read()

    truncated = len(raw) > _APP_SOURCE_SIZE_CAP
    content_bytes = raw[:_APP_SOURCE_SIZE_CAP] if truncated else raw
    content = content_bytes.decode("utf-8", errors="replace")

    return {
        "app_name": app_name,
        "filepath": str(resolved),
        "size_bytes": len(raw),
        "truncated": truncated,
        "content": content,
    }


def _serialize_log(entry: LogEntry) -> dict[str, Any]:
    return {
        "timestamp": entry.timestamp.isoformat(),
        "level": entry.level,
        "logger_name": entry.logger_name,
        "app_name": entry.app_name,
        "message": entry.message,
    }


def _serialize_app(app: AppWrapper) -> dict[str, Any]:
    return {
        "app_name": app.app_name,
        "class_name": app.class_name,
        "filepath": app.filepath,
        "module_name": app.module_name,
        "status": str(app.status),
    }


def _app_name_matches(entry_app_name: str | None, filter_name: str) -> bool:
    return entry_app_name == filter_name or (entry_app_name is not None and entry_app_name.endswith(f".{filter_name}"))


@dataclass
class McpTools:
    get_all_apps_by_name: Callable[[], Awaitable[dict[str, AppWrapper]]]
    get_log_entries: Callable[..., list[LogEntry]]
    # Returns the ring buffer's oldest retained timestamp (the
    # in-memory floor) so fall-through queries know when to reach into persistent
    # history. None when unwired (persistence off / older callers).
    log_floor_source: Callable[[], dt.datetime | None] | None = None
    subscribe_logs: Callable[[], asyncio.Queue[LogEntry]] | None = None
    unsubscribe_logs: Callable[[asyncio.Queue[LogEntry]], None] | None = None
    restart_app_callable: Callable[[str], Awaitable[AppActionResult]] | None = None
    request_shutdown: Callable[[], None] | None = None
    # Recent reload events + reload-on-demand.
    get_reload_history: Callable[[int | None], list[ReloadEvent]] | None = None
    reload_on_demand: Callable[[str], Awaitable[Any]] | None = None
    # Recent watchdog auto-restart records. Named *_source to avoid
    # shadowing the ``get_watchdog_history`` tool method below (a same-named
    # dataclass field would override the method on instances).
    watchdog_history_source: Callable[[int | None], list[Any]] | None = None
    # Home-debugging tools backed by HA state cache and registry.
    hass_core: HassCore | None = None
    # The configured app_path for source-file containment check.
    app_path: str | None = None
    # Generic fire_event tool. Off unless a callable is wired AND the
    # config flag is set. ``fire_event_callable(event, data)`` fires onto the HA
    # bus. ``allow_fire_event`` gates the tool; when False, the tool is not
    # exposed and invocation is rejected even if the callable exists.
    fire_event_callable: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None
    allow_fire_event: bool = False
    # Minimal info for apps that failed at initialize() with no live instance,
    # which are absent from get_all_apps_by_name. Lets find_failing_apps /
    # get_engine_stats surface a failed-at-init app instead of dropping it.
    get_failed_app_infos: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None

    async def list_apps(self, status: str | None = None) -> list[dict[str, Any]]:
        apps = await self.get_all_apps_by_name()
        result = [_serialize_app(a) for a in apps.values()]
        if status is not None:
            result = [a for a in result if a["status"] == status]
        return result

    async def get_app(self, app_name: str) -> dict[str, Any] | None:
        apps = await self.get_all_apps_by_name()
        if app_name not in apps:
            return None
        app = apps[app_name]
        base = _serialize_app(app)
        base["callback_counts"] = {
            "scheduler": len(app.scheduler_callbacks),
            "event": len(app.event_callbacks),
            "webhook": len(app.webhook_callbacks),
            "mqtt": len(app.mqtt_callbacks),
        }
        return base

    async def list_callbacks(self, app_name: str) -> list[dict[str, Any]] | None:
        apps = await self.get_all_apps_by_name()
        if app_name not in apps:
            return None
        app = apps[app_name]
        out: list[dict[str, Any]] = []
        for kind, registry in (
            ("scheduler", app.scheduler_callbacks),
            ("event", app.event_callbacks),
            ("webhook", app.webhook_callbacks),
            ("mqtt", app.mqtt_callbacks),
        ):
            out.extend(
                {
                    "id": reg.id,
                    "kind": kind,
                    "is_registered": reg.is_registered,
                    "times_called": reg.times_called,
                    "last_call_datetime": reg.last_call_datetime.isoformat() if reg.last_call_datetime else None,
                    "last_error_datetime": reg.last_error_datetime.isoformat() if reg.last_error_datetime else None,
                    # Listener filters + pending stable-state timers.
                    "description": getattr(reg, "description", None),
                }
                for reg in registry.values()
            )
        return out

    async def get_callback_history(
        self,
        app_name: str,
        callback_id: str,
        limit: int = 20,
    ) -> dict[str, Any] | None:
        """Return newest-first invocation history for one callback.

        Answers "why did (or didn't) this callback fire?": each record carries
        the outcome (ok / error / skipped-not-running / skipped-filtered /
        skipped-overlap / skipped-missed),
        duration, trigger summary, truncated payload, exception repr, traceback
        tail, and skip reason.

        Returns ``None`` when the app is unknown. When the app exists but the
        callback id is not registered, returns a record set with an empty list
        and ``callback_found: false`` so the agent can distinguish "no history
        yet" from "no such callback".
        """
        apps = await self.get_all_apps_by_name()
        if app_name not in apps:
            return None
        app = apps[app_name]

        registration = app.find_callback_registration(callback_id)
        records = app.get_callback_history(callback_id, limit)
        in_memory = [r.to_dict() for r in records]
        # Fall through to persistent history below the in-memory
        # floor (the oldest retained record's timestamp) when persistence is on.
        floor = records[-1].timestamp if records else None
        merged = await merge_callback_history_with_history(
            in_memory,
            app_name=app_name,
            callback_id=callback_id,
            floor=floor,
            limit=limit,
        )
        return {
            "app_name": app_name,
            "callback_id": callback_id,
            "callback_found": registration is not None,
            "count": len(merged),
            "records": merged,
        }

    async def get_logs(
        self,
        *,
        app_name: str | None = None,
        level: str | None = None,
        since: dt.datetime | None = None,
        contains: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Fetch filtered log entries from the ring buffer.

        `limit` is applied at the buffer level alongside `app_name` and `level`.
        `since` and `contains` are then applied as post-filters, so the result may
        contain fewer than `limit` entries even when more matching entries exist
        further back in the buffer.

        when history persistence is enabled AND the requested
        `since` predates what the in-memory buffer still holds, persistent rows
        below the buffer floor are merged in (deduped on timestamp+logger+message,
        newest-first ordering preserved). Degrades to memory-only on any storage
        error.
        """
        min_level = parse_log_level(level) if level else None
        entries = self.get_log_entries(app_name=app_name, min_level=min_level, limit=limit)
        if since is not None:
            entries = [e for e in entries if e.timestamp >= since]
        if contains is not None:
            needle = contains.lower()
            entries = [e for e in entries if needle in e.message.lower()]

        merged = await merge_logs_with_history(
            entries,
            floor=self.log_floor_source() if self.log_floor_source is not None else None,
            app_name=app_name,
            min_level=min_level,
            since=since,
            contains=contains,
            limit=limit,
        )
        return [_serialize_log(e) for e in merged]

    async def find_failing_apps(self, error_lines: int = 5) -> list[dict[str, Any]]:
        apps = await self.get_all_apps_by_name()
        result: list[dict[str, Any]] = []
        seen: set[str] = set()

        def _append(entry: dict[str, Any]) -> None:
            seen.add(entry["app_name"])
            errors = self.get_log_entries(
                app_name=entry["app_name"],
                min_level=logging.ERROR,
                limit=error_lines,
            )
            entry["recent_errors"] = [_serialize_log(e) for e in errors]
            result.append(entry)

        for app in apps.values():
            if app.status != "failed":
                continue
            _append(_serialize_app(app))

        # Apps that failed at initialize() have no live instance, so they are
        # absent from get_all_apps_by_name above. Surface them too.
        if self.get_failed_app_infos is not None:
            for info in await self.get_failed_app_infos():
                if info["app_name"] not in seen:
                    _append(dict(info))

        return result

    async def tail_logs(
        self,
        *,
        app_name: str | None = None,
        level: str | None = None,
        contains: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream new log entries as they arrive.

        Filters mirror get_logs (including app_name suffix-matching) but apply
        per-entry, not at the buffer level. The generator runs until the consumer
        breaks the loop or cancels.
        """
        if self.subscribe_logs is None or self.unsubscribe_logs is None:
            msg = "tail_logs requires subscribe_logs/unsubscribe_logs to be configured"
            raise RuntimeError(msg)

        min_level = parse_log_level(level) if level else None
        needle = contains.lower() if contains else None

        queue = self.subscribe_logs()
        try:
            while True:
                entry = await queue.get()
                dropped_count = getattr(queue, "consume_dropped_count", lambda: 0)()
                if dropped_count:
                    yield {
                        "type": "dropped_log_entries",
                        "dropped_count": dropped_count,
                    }
                if app_name is not None and not _app_name_matches(entry.app_name, app_name):
                    continue
                if min_level is not None and entry.level_no < min_level:
                    continue
                if needle is not None and needle not in entry.message.lower():
                    continue
                yield _serialize_log(entry)
        finally:
            self.unsubscribe_logs(queue)

    async def get_engine_stats(self) -> dict[str, Any]:
        apps = await self.get_all_apps_by_name()
        counts: dict[str, int] = {}
        callback_total = 0
        for app in apps.values():
            status_key = str(app.status)
            counts[status_key] = counts.get(status_key, 0) + 1
            callback_total += (
                len(app.scheduler_callbacks)
                + len(app.event_callbacks)
                + len(app.webhook_callbacks)
                + len(app.mqtt_callbacks)
            )
        # Include apps that failed at initialize() (no live instance, so absent
        # from get_all_apps_by_name) in the status counts.
        if self.get_failed_app_infos is not None:
            for info in await self.get_failed_app_infos():
                status_key = str(info["status"])
                counts[status_key] = counts.get(status_key, 0) + 1
        return {
            "app_counts_by_status": counts,
            "callback_count_total": callback_total,
        }

    async def get_recent_reloads(self, limit: int = 20) -> dict[str, Any]:
        """Return newest-first recent hot-reload events.

        Answers "did my last save take, which apps restarted/failed, and is the
        house still running the OLD code?". Each record carries the trigger
        files, modules reloaded, per-app outcomes (with before/after status and
        a ``regressed`` flag), the aggregate outcome (ok/partial/aborted/noop),
        ``old_code_still_running`` (true on a syntax/import failure), the first
        error line, and a one-line ``summary``.
        """
        if self.get_reload_history is None:
            return {"count": 0, "reloads": []}
        events = self.get_reload_history(limit)
        return {
            "count": len(events),
            "reloads": [e.to_dict() for e in events],
        }

    async def get_watchdog_history(self, limit: int = 20) -> dict[str, Any]:
        """Return newest-first watchdog auto-restart records.

        Answers "was this app auto-restarted, how many times, and did the
        watchdog give up?". Each record carries the app name, attempt number,
        the max-retry cap, the backoff waited, the outcome (recovered /
        retry_scheduled / exhausted), and the last error summary.
        """
        if self.watchdog_history_source is None:
            return {"count": 0, "restarts": []}
        records = self.watchdog_history_source(limit)
        return {
            "count": len(records),
            "restarts": [r.to_dict() for r in records],
        }

    async def reload(self, target: str) -> dict[str, Any]:
        """Hot-reload an app file or app name on demand.

        ``target`` may be an app name or a file path under the apps directory.
        This routes through the identical ``process_file_changed`` cascade the
        file watcher uses, so on-demand and file-triggered reloads behave the
        same. Unlike ``restart_app`` (which only re-initializes the app),
        ``reload`` also re-imports the module — picking up source edits.
        """
        if not target.strip():
            return {"success": False, "message": "target must be a non-empty app name or file path"}
        if self.reload_on_demand is None:
            return {"success": False, "message": "reload is not configured on this server"}
        result = await self.reload_on_demand(target)
        event = getattr(result, "event", None)
        return {
            "success": bool(getattr(result, "success", False)),
            "message": str(getattr(result, "message", "")),
            "event": event.to_dict() if event is not None else None,
        }

    async def restart_app(self, app_name: str, *, confirm: bool = False) -> dict[str, Any]:
        if not confirm:
            return {"success": False, "message": "confirm=true required to restart an app"}
        if not app_name.strip():
            return {"success": False, "message": "app_name must be a non-empty string"}
        if self.restart_app_callable is None:
            return {"success": False, "message": "restart_app is not configured on this server"}
        result = await self.restart_app_callable(app_name)
        return {"success": result.success, "message": result.message}

    async def list_servent_entities(self, app_name: str | None = None) -> dict[str, Any]:
        """List servent entities created by Domovoy apps.

        Returns a list of entities grouped by app, including servent_id, entity_type,
        name, and entity_id (when resolved). If app_name is provided, filters to
        that app only.
        """
        apps = await self.get_all_apps_by_name()
        if app_name is not None and app_name not in apps:
            return {"app_name": app_name, "entities": []}

        result: dict[str, Any] = {}
        apps_to_list = {app_name: apps[app_name]} if app_name is not None else apps

        for name, app in apps_to_list.items():
            entities_list = []
            try:
                servents_plugin = app.get_plugin(ServentsPlugin)
                if servents_plugin is not None:
                    entities_list = servents_plugin.list_entities()
            except Exception:  # noqa: S110
                # Gracefully handle missing servents plugin or other errors
                pass
            result[name] = entities_list

        if app_name is not None:
            return {
                "app_name": app_name,
                "entities": result.get(app_name, []),
            }

        return {
            "apps": result,
        }

    async def get_entity_state(self, entity_id: str) -> dict[str, Any]:
        """Return the cached HA state for one entity.

        Returns a clear error dict when HA is not configured or the entity is
        not in the cache.  No extra HA round-trip is needed — the state is read
        directly from the in-memory ``HassCore`` entity-state cache.
        """
        if self.hass_core is None:
            return {"error": "HA is not configured on this Domovoy instance"}
        eid = get_type_instance_for_entity_id(entity_id)
        state: EntityState | None = self.hass_core.get_state(eid)
        if state is None:
            return {"error": f"entity not found in cache: {entity_id}"}
        return {
            "entity_id": str(state.entity_id),
            "state": state.state,
            "attributes": dict(state.attributes),
            "last_changed": state.last_changed.isoformat(),
            "last_updated": state.last_updated.isoformat(),
        }

    async def search_entities(self, query: str) -> list[dict[str, Any]]:
        """Search the HA state cache and entity registry by id/name/area/label.

        ``query`` is matched (case-insensitive substring) against:
        - entity_id string representation
        - ``friendly_name`` attribute from the state cache
        - area name from the entity registry (if the registry is primed)
        - label names from the entity registry

        Returns up to 50 results.  When HA is disabled, returns an empty list.
        """
        if self.hass_core is None:
            return []
        needle = query.strip().lower()
        if not needle:
            return []

        # Gather registry entries for enrichment (area/label lookup).
        registry_entities = self.hass_core.get_registry_entities()
        registry_areas = self.hass_core.get_registry_areas()

        results: list[dict[str, Any]] = []
        for entity_state in self.hass_core.get_all_entities():
            eid_str = str(entity_state.entity_id)
            friendly_name: str = str(entity_state.attributes.get("friendly_name", ""))

            # Registry enrichment (optional — registries may not be primed yet).
            reg_entry = registry_entities.get(entity_state.entity_id)
            area_name = ""
            label_names: list[str] = []
            if reg_entry is not None:
                if reg_entry.area_id:
                    area = registry_areas.get(reg_entry.area_id)
                    area_name = area.name if area else ""
                label_names = reg_entry.labels

            if not (
                needle in eid_str.lower()
                or needle in friendly_name.lower()
                or needle in area_name.lower()
                or any(needle in lbl.lower() for lbl in label_names)
            ):
                continue

            results.append(
                {
                    "entity_id": eid_str,
                    "state": entity_state.state,
                    "friendly_name": friendly_name or None,
                    "area": area_name or None,
                    "labels": label_names,
                    "last_changed": entity_state.last_changed.isoformat(),
                },
            )
            if len(results) >= 50:
                break
        return results

    async def get_app_source(self, app_name: str) -> dict[str, Any]:
        """Return the source file contents for a registered app.

        Path containment: the file must be under ``app_path`` when configured.
        Files outside the app directory (config, secrets, etc.) are refused.
        Large files are truncated at ``_APP_SOURCE_SIZE_CAP`` bytes with a
        ``truncated`` flag in the response.
        """
        apps = await self.get_all_apps_by_name()
        if app_name not in apps:
            return {"error": f"app not found: {app_name}"}

        filepath = apps[app_name].filepath
        if not filepath:
            return {"error": f"app {app_name!r} has no filepath recorded"}

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _read_app_source, filepath, self.app_path, app_name)

    async def list_webhooks(self) -> list[dict[str, Any]]:
        """List all registered webhook routes across all apps.

        Returns a flat list of ``{app_name, path, methods, has_auth}`` records.
        """
        apps = await self.get_all_apps_by_name()
        result: list[dict[str, Any]] = []
        for app_name, app in apps.items():
            result.extend(
                {
                    "app_name": app_name,
                    "path": reg.webhook_path,
                    "methods": reg.allowed_methods,
                    "has_auth": reg.auth_policy is not None,
                }
                for reg in app.webhook_callbacks.values()
            )
        return result

    async def get_recent_errors_summary(self, hours: float = 24.0) -> dict[str, Any]:
        """Return grouped ERROR+ log counts per app over the last ``hours`` hours.

        One entry per app with error_count, first/last occurrence timestamps,
        and a sample message (the most recent error, truncated to 200 chars).
        Results are sorted by error_count descending.  The window is measured
        backwards from ``now()`` using the ring-buffer timestamps.
        """
        cutoff = dt.datetime.now(tz=dt.UTC) - dt.timedelta(hours=hours)
        entries = self.get_log_entries(min_level=logging.ERROR, limit=10000)

        # Group by app_name (None entries are attributed to the engine)
        per_app: dict[str, dict[str, Any]] = {}
        for entry in entries:
            if entry.timestamp < cutoff:
                continue
            key = entry.app_name or "__engine__"
            if key not in per_app:
                per_app[key] = {
                    "app_name": key,
                    "error_count": 0,
                    "first_occurrence": entry.timestamp,
                    "last_occurrence": entry.timestamp,
                    "sample_message": entry.message,
                }
            rec = per_app[key]
            rec["error_count"] += 1
            rec["first_occurrence"] = min(rec["first_occurrence"], entry.timestamp)
            if entry.timestamp > rec["last_occurrence"]:
                rec["last_occurrence"] = entry.timestamp
                rec["sample_message"] = entry.message

        # Serialize and sort
        rows = sorted(per_app.values(), key=lambda r: r["error_count"], reverse=True)
        for row in rows:
            row["first_occurrence"] = row["first_occurrence"].isoformat()
            row["last_occurrence"] = row["last_occurrence"].isoformat()
            row["sample_message"] = row["sample_message"][:200]

        return {
            "hours": hours,
            "app_count": len(rows),
            "errors": rows,
        }

    async def get_entity_history(
        self,
        entity_id: str,
        *,
        hours: float = 1.0,
    ) -> dict[str, Any]:
        """Return recent state history for one entity via the HA recorder.

        History is fetched live from HA (not the state cache), so it survives
        restarts and captures changes that happened before Domovoy connected.
        ``hours`` controls how far back to look (default 1 hour, max 72 hours).

        Returns ``{"error": ...}`` when HA is disabled, disconnected, or the
        history fetch fails.
        """
        if self.hass_core is None:
            return {"error": "HA is not configured on this Domovoy instance"}
        if not self.hass_core.is_connected():
            return {"error": "HA is not currently connected"}

        hours = min(max(hours, 0.0), 72.0)
        eid = get_type_instance_for_entity_id(entity_id)
        now = dt.datetime.now(tz=dt.UTC)
        start = now - dt.timedelta(hours=hours)

        try:
            raw = await self.hass_core.get_history(
                [eid],
                start,
                end=None,
                minimal=True,
                significant_changes_only=False,
            )
        except Exception as exc:  # catch-all: any HA error becomes error dict
            return {"error": f"history fetch failed: {exc}"}

        records_raw: list[dict[str, Any]] = raw.get(str(eid), [])
        records = [HistoricalState.from_dict(r) for r in records_raw]
        serialized = [
            {
                "state": s.state,
                "last_changed": s.last_changed.isoformat(),
                "last_updated": s.last_updated.isoformat(),
            }
            for s in records
        ]
        return {
            "entity_id": str(eid),
            "hours": hours,
            "count": len(serialized),
            "history": serialized,
        }

    async def list_app_actions(self, app_name: str | None = None) -> dict[str, Any]:
        """List opt-in app actions exposed to MCP agents.

        Returns a flat list of ``{app_name, name, description, params_schema}``
        records across all apps, or a single app's actions when ``app_name`` is
        given. Nothing appears here unless an app called
        ``meta.expose_mcp_action(...)`` — this is the discovery surface for the
        ``invoke_app_action`` mutating tool.
        """
        apps = await self.get_all_apps_by_name()
        if app_name is not None and app_name not in apps:
            return {"app_name": app_name, "actions": []}

        apps_to_list = {app_name: apps[app_name]} if app_name is not None else apps
        actions: list[dict[str, Any]] = []
        for name, app in apps_to_list.items():
            actions.extend({"app_name": name, **reg.to_dict()} for reg in app.list_action_registrations())
        return {"count": len(actions), "actions": actions}

    async def invoke_app_action(
        self,
        app_name: str,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Invoke an opt-in app action by name (mutating).

        Every action is mutating, so ``confirm=true`` is required. The action's
        args are validated against its declared parameter schema before the
        callback runs. The callback runs through the app's normal callback
        instrumentation (callback history), so exceptions are logged, recorded, and
        returned here as a structured error — they never crash the MCP server or
        the app. Returns ``{success, result}`` on success, or ``{success: false,
        error, code}`` on any failure.
        """
        if not confirm:
            return {"success": False, "message": "confirm=true required to invoke an app action"}

        apps = await self.get_all_apps_by_name()
        app = apps.get(app_name)
        if app is None:
            return {"success": False, "error": f"app not found: {app_name}", "code": "unknown_app"}

        try:
            result = await app.invoke_action(action, args or {})
        except AppActionError as exc:
            return {"success": False, "error": exc.message, "code": exc.code}
        except Exception as exc:  # action body raised — instrumentation already logged it
            return {
                "success": False,
                "error": f"action raised: {exc}",
                "code": "action_error",
            }
        return {"success": True, "result": result}

    async def fire_event(
        self,
        event: str,
        data: dict[str, Any] | None = None,
        *,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Fire a custom event onto the Home Assistant event bus (mutating).

        Config-gated: only exposed when ``webapi.mcp.enable_fire_event: true``.
        This is the generic escape hatch — it can drive any HA automation
        listening for the event — so it is off by default and requires
        ``confirm=true``. Returns a structured error when HA is not configured.
        """
        if not self.allow_fire_event or self.fire_event_callable is None:
            return {"success": False, "message": "fire_event is disabled (set webapi.mcp.enable_fire_event: true)"}
        if not confirm:
            return {"success": False, "message": "confirm=true required to fire an event"}
        if not event or not event.strip():
            return {"success": False, "message": "event must be a non-empty string"}
        try:
            await self.fire_event_callable(event, data or {})
        except Exception as exc:
            return {"success": False, "error": f"fire_event failed: {exc}"}
        return {"success": True, "message": f"fired event {event!r}"}

    async def shutdown_engine(self, *, confirm: bool = False) -> dict[str, Any]:
        if not confirm:
            return {"success": False, "message": "confirm=true required to shut down the engine"}
        if self.request_shutdown is None:
            return {"success": False, "message": "shutdown is not configured on this server"}
        self.request_shutdown()
        return {"success": True, "message": "shutdown initiated"}
