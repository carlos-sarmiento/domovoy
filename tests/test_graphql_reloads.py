"""GraphQL ``recentReloads`` query + reload mutations.

Builds the real schema and executes queries/mutations so the resolvers + type
mapping are covered.
"""

from __future__ import annotations

import datetime
from typing import Any

from domovoy.core.reload_history import (
    AppReloadOutcome,
    AppReloadStatus,
    ReloadEvent,
    ReloadOutcome,
    ReloadTrigger,
)
from domovoy.core.services.webapi.schema import build_schema


def _no_apps() -> Any:
    async def _inner() -> dict[str, Any]:
        return {}

    return _inner


def _no_logs(**_: Any) -> list[Any]:
    return []


def _sample_event() -> ReloadEvent:
    return ReloadEvent(
        reload_id=7,
        timestamp=datetime.datetime(2026, 1, 2, 3, 4, tzinfo=datetime.UTC),
        trigger=ReloadTrigger.FILE_CHANGE,
        trigger_files=["/apps/lighting_apps.py"],
        modules_reloaded=["apps.lighting_apps"],
        apps_terminated=["sunset_light", "pool_pump"],
        apps_started=["sunset_light"],
        app_outcomes=[
            AppReloadOutcome(app_name="sunset_light", status=AppReloadStatus.RUNNING, status_before="running"),
            AppReloadOutcome(
                app_name="pool_pump",
                status=AppReloadStatus.FAILED,
                status_before="running",
                first_error_line="ValueError: bad",
            ),
        ],
        outcome=ReloadOutcome.PARTIAL,
        old_code_still_running=False,
        first_error_line=None,
        duration_ms=812.0,
    )


async def test_recent_reloads_query_maps_fields() -> None:
    events = [_sample_event()]

    schema = build_schema(
        get_all_apps_by_name=_no_apps(),
        get_log_entries=_no_logs,
        request_shutdown=None,
        get_reload_history=lambda _limit: events,
    )

    result = await schema.execute(
        """
        query {
          recentReloads(limit: 5) {
            reloadId
            trigger
            outcome
            oldCodeStillRunning
            appsStarted
            summary
            appOutcomes { appName status regressed firstErrorLine }
          }
        }
        """,
    )
    assert result.errors is None
    assert result.data is not None
    reloads = result.data["recentReloads"]
    assert len(reloads) == 1
    r = reloads[0]
    assert r["reloadId"] == 7
    assert r["trigger"] == "file_change"
    assert r["outcome"] == "partial"
    assert r["oldCodeStillRunning"] is False
    assert r["appsStarted"] == ["sunset_light"]
    assert "restarted OK" in r["summary"]
    pool = next(o for o in r["appOutcomes"] if o["appName"] == "pool_pump")
    assert pool["status"] == "failed"
    assert pool["regressed"] is True
    assert pool["firstErrorLine"] == "ValueError: bad"


async def test_recent_reloads_empty_without_history_getter() -> None:
    schema = build_schema(
        get_all_apps_by_name=_no_apps(),
        get_log_entries=_no_logs,
        request_shutdown=None,
    )
    result = await schema.execute("query { recentReloads { reloadId } }")
    assert result.errors is None
    assert result.data is not None
    assert result.data["recentReloads"] == []


async def test_reload_app_mutation_routes_through_reload_on_demand() -> None:
    calls: list[str] = []

    class _Result:
        success = True
        message = "Reload #1 of /apps/a_apps.py: 1 app(s) restarted OK (a) in 5ms"
        event = _sample_event()

    async def _reload(target: str) -> _Result:
        calls.append(target)
        return _Result()

    schema = build_schema(
        get_all_apps_by_name=_no_apps(),
        get_log_entries=_no_logs,
        request_shutdown=None,
        reload_on_demand=_reload,
        enable_reload_mutation=True,
    )

    result = await schema.execute(
        'mutation { reloadApp(appName: "a") { success message event { reloadId } } }',
    )
    assert result.errors is None
    assert result.data is not None
    assert calls == ["a"]
    payload = result.data["reloadApp"]
    assert payload["success"] is True
    assert payload["event"]["reloadId"] == 7


async def test_reload_file_mutation_disabled_when_no_callable() -> None:
    schema = build_schema(
        get_all_apps_by_name=_no_apps(),
        get_log_entries=_no_logs,
        request_shutdown=None,
    )
    result = await schema.execute('mutation { reloadFile(path: "/apps/a_apps.py") { success message } }')
    assert result.errors is None
    assert result.data is not None
    assert result.data["reloadFile"]["success"] is False
    assert "disabled" in result.data["reloadFile"]["message"]
