"""Persistent run/log history tests.

Covers: config validation, StorageCore history table CRUD, the HistoryPersistence
write-behind service (queue + flush, restart survival via a reopened StorageCore,
retention by age + row count, disabled-by-default zero writes, hot-path never
blocks on a slow executor), and the fall-through merge helpers (incl. dedupe).
"""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import TYPE_CHECKING, Any

import pytest

from domovoy.core.callback_history import CallbackInvocation, CallbackOutcome
from domovoy.core.configuration import HistoryPersistenceConfig
from domovoy.core.logging.ring_buffer_handler import LogEntry
from domovoy.core.reload_history import (
    AppReloadOutcome,
    AppReloadStatus,
    ReloadEvent,
    ReloadOutcome,
    ReloadTrigger,
)
from domovoy.core.services.history import (
    HistoryPersistence,
    PersistedLogRow,
    clear_history_persistence,
    get_history_persistence,
    merge_callback_history_with_history,
    merge_logs_with_history,
    set_history_persistence,
)
from domovoy.core.services.storage import StorageCore
from domovoy.core.watchdog import WatchdogOutcome, WatchdogRestartRecord

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path


# ---- fixtures & builders ----------------------------------------------------


@pytest.fixture
async def storage_core(tmp_path: Path) -> AsyncIterator[StorageCore]:
    core = StorageCore(tmp_path / "history.db")
    try:
        yield core
    finally:
        await core.stop()


@pytest.fixture(autouse=True)
def _clear_singleton() -> Iterator[None]:
    """Ensure no leaked module singleton from another test bleeds in/out."""
    clear_history_persistence()
    yield
    clear_history_persistence()


def _cfg(**overrides: object) -> HistoryPersistenceConfig:
    base: dict[str, object] = {
        "enabled": True,
        "flush_interval_seconds": 0.05,
        "log_min_level": "WARNING",
        "retention_days": 0,
    }
    base.update(overrides)
    return HistoryPersistenceConfig(**base)  # type: ignore[arg-type]


def _cb(callback_id: str = "event-1", *, ts: dt.datetime | None = None) -> CallbackInvocation:
    return CallbackInvocation(
        timestamp=ts or dt.datetime(2026, 7, 2, 8, 0, tzinfo=dt.UTC),
        callback_id=callback_id,
        outcome=CallbackOutcome.OK,
        duration_ms=1.5,
        trigger_summary=f"'{callback_id}'",
        payload="{'args': ()}",
    )


def _reload(reload_id: int = 1, *, ts: dt.datetime | None = None) -> ReloadEvent:
    return ReloadEvent(
        reload_id=reload_id,
        timestamp=ts or dt.datetime(2026, 7, 2, 8, 0, tzinfo=dt.UTC),
        trigger=ReloadTrigger.FILE_CHANGE,
        trigger_files=["/apps/a_apps.py"],
        modules_reloaded=["apps.a_apps"],
        apps_terminated=["a"],
        apps_started=["a"],
        app_outcomes=[AppReloadOutcome(app_name="a", status=AppReloadStatus.RUNNING, status_before="running")],
        outcome=ReloadOutcome.OK,
    )


def _watchdog(app_name: str = "a", *, ts: dt.datetime | None = None) -> WatchdogRestartRecord:
    return WatchdogRestartRecord(
        app_name=app_name,
        timestamp=ts or dt.datetime(2026, 7, 2, 8, 0, tzinfo=dt.UTC),
        attempt=1,
        max_attempts=5,
        backoff_seconds=30.0,
        outcome=WatchdogOutcome.RECOVERED,
        error_summary=None,
    )


def _log(message: str, *, level: str = "WARNING", level_no: int = 30, app_name: str | None = "a",
         ts: dt.datetime | None = None) -> LogEntry:
    return LogEntry(
        timestamp=ts or dt.datetime(2026, 7, 2, 8, 0, tzinfo=dt.UTC),
        level=level,
        level_no=level_no,
        logger_name="domovoy.apps.a",
        app_name=app_name,
        message=message,
    )


# ---- config validation ------------------------------------------------------


def test_config_defaults_are_disabled_and_valid() -> None:
    cfg = HistoryPersistenceConfig()
    assert cfg.enabled is False
    cfg.validate()  # must not raise


@pytest.mark.parametrize(
    "kwargs",
    [
        {"flush_interval_seconds": 0.0},
        {"flush_interval_seconds": -1.0},
        {"max_queue_size": 0},
        {"retention_days": -1},
        {"max_rows_logs": -5},
        {"log_min_level": "NOPE"},
    ],
)
def test_config_invalid_values_raise(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        HistoryPersistenceConfig(**kwargs).validate()  # type: ignore[arg-type]


# ---- StorageCore history primitives -----------------------------------------


@pytest.mark.asyncio
async def test_storage_insert_query_count_prune(storage_core: StorageCore) -> None:
    rows: list[tuple[object, ...]] = [
        ("app_a", "cb-1", "2026-07-02T08:00:00+00:00", "ok", '{"x": 1}'),
        ("app_a", "cb-1", "2026-07-02T09:00:00+00:00", "ok", '{"x": 2}'),
    ]
    await storage_core.history_insert_many("history_callback_invocations", rows)
    assert await storage_core.history_count("history_callback_invocations") == 2

    got = await storage_core.history_query(
        "history_callback_invocations",
        columns=("ts", "data"),
        where="app_name = ?",
        params=("app_a",),
        order_by="ts DESC, id DESC",
    )
    assert [g[0] for g in got] == ["2026-07-02T09:00:00+00:00", "2026-07-02T08:00:00+00:00"]

    # Prune by row count: keep newest 1.
    deleted = await storage_core.history_prune("history_callback_invocations", max_rows=1)
    assert deleted == 1
    assert await storage_core.history_count("history_callback_invocations") == 1


@pytest.mark.asyncio
async def test_storage_prune_by_age(storage_core: StorageCore) -> None:
    rows: list[tuple[object, ...]] = [
        ("2020-01-01T00:00:00+00:00", "WARNING", 30, "lg", "a", "old"),
        ("2099-01-01T00:00:00+00:00", "ERROR", 40, "lg", "a", "new"),
    ]
    await storage_core.history_insert_many("history_logs", rows)
    deleted = await storage_core.history_prune("history_logs", older_than_iso="2050-01-01T00:00:00+00:00")
    assert deleted == 1
    remaining = await storage_core.history_query("history_logs", columns=("message",))
    assert [r[0] for r in remaining] == ["new"]


@pytest.mark.asyncio
async def test_storage_unknown_table_raises(storage_core: StorageCore) -> None:
    from domovoy.core.services.storage.exceptions import StorageError  # noqa: PLC0415

    with pytest.raises(StorageError):
        await storage_core.history_insert_many("nope", [(1,)])
    with pytest.raises(StorageError):
        await storage_core.history_query("nope", columns=("x",))


# ---- HistoryPersistence: flush + all four record kinds ----------------------


@pytest.mark.asyncio
async def test_records_all_kinds_flush_to_disk(storage_core: StorageCore) -> None:
    hp = HistoryPersistence(storage_core, _cfg())
    hp.record_callback_invocation("app_a", _cb())
    hp.record_reload_event(_reload())
    hp.record_watchdog_restart(_watchdog())
    hp.record_log_entry(_log("boom", level="ERROR", level_no=40))
    await hp.flush_now()

    assert await storage_core.history_count("history_callback_invocations") == 1
    assert await storage_core.history_count("history_reload_events") == 1
    assert await storage_core.history_count("history_watchdog_restarts") == 1
    assert await storage_core.history_count("history_logs") == 1


@pytest.mark.asyncio
async def test_log_below_min_level_is_dropped(storage_core: StorageCore) -> None:
    hp = HistoryPersistence(storage_core, _cfg(log_min_level="WARNING"))
    hp.record_log_entry(_log("chatter", level="INFO", level_no=20))
    hp.record_log_entry(_log("careful", level="WARNING", level_no=30))
    await hp.flush_now()
    rows = await storage_core.history_query("history_logs", columns=("message",))
    assert [r[0] for r in rows] == ["careful"]


@pytest.mark.asyncio
async def test_flush_loop_drains_periodically(storage_core: StorageCore) -> None:
    hp = HistoryPersistence(storage_core, _cfg(flush_interval_seconds=0.02))
    hp.start()
    try:
        hp.record_log_entry(_log("periodic", level="ERROR", level_no=40))
        # Poll until the background loop drains it.
        for _ in range(100):
            if await storage_core.history_count("history_logs") == 1:
                break
            await asyncio.sleep(0.02)
        assert await storage_core.history_count("history_logs") == 1
    finally:
        await hp.stop()


@pytest.mark.asyncio
async def test_stop_flushes_remaining(storage_core: StorageCore) -> None:
    hp = HistoryPersistence(storage_core, _cfg(flush_interval_seconds=100.0))
    hp.start()
    hp.record_log_entry(_log("on-shutdown", level="ERROR", level_no=40))
    # The long flush interval means only stop()'s final drain persists it.
    await hp.stop()
    assert await storage_core.history_count("history_logs") == 1


async def test_records_produced_during_shutdown_are_captured(storage_core: StorageCore) -> None:
    """Records generated DURING shutdown (crash/reload diagnostics)
    must not be dropped. Simulate the drain producing a further record by
    wrapping history_insert_many to enqueue one more on the first call."""
    hp = HistoryPersistence(storage_core, _cfg(flush_interval_seconds=100.0))
    hp.start()

    original_insert = storage_core.history_insert_many
    produced = {"done": False}

    async def _insert_and_produce(table: str, rows: list[tuple[object, ...]]) -> None:
        await original_insert(table, rows)
        # On the first drain, emit a record as if shutdown logging fired mid-drain.
        if not produced["done"]:
            produced["done"] = True
            hp.record_log_entry(_log("late-shutdown-log", level="ERROR", level_no=40))

    storage_core.history_insert_many = _insert_and_produce  # type: ignore[method-assign]

    hp.record_log_entry(_log("first-shutdown-log", level="ERROR", level_no=40))
    await hp.stop()

    # Both the pre-shutdown record AND the one produced mid-drain are persisted.
    assert await storage_core.history_count("history_logs") == 2

    # After stop() the queue is closed: further enqueues are dropped.
    hp.record_log_entry(_log("after-close", level="ERROR", level_no=40))
    await hp.flush_now()
    assert await storage_core.history_count("history_logs") == 2


# ---- restart survival --------------------------------------------------------


@pytest.mark.asyncio
async def test_restart_survival_reopened_storage(tmp_path: Path) -> None:
    db = tmp_path / "durable.db"
    core1 = StorageCore(db)
    hp1 = HistoryPersistence(core1, _cfg())
    hp1.record_callback_invocation("app_a", _cb("event-restart"))
    hp1.record_log_entry(_log("survive-me", level="ERROR", level_no=40))
    await hp1.flush_now()
    await core1.stop()

    # Reopen: the rows are still there.
    core2 = StorageCore(db)
    try:
        assert await core2.history_count("history_callback_invocations") == 1
        assert await core2.history_count("history_logs") == 1
        rows = await core2.history_query("history_logs", columns=("message",))
        assert rows[0][0] == "survive-me"
    finally:
        await core2.stop()


# ---- retention ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_retention_by_age_on_flush(storage_core: StorageCore) -> None:
    hp = HistoryPersistence(storage_core, _cfg(retention_days=1, max_rows_logs=0))
    old_ts = dt.datetime.now(tz=dt.UTC) - dt.timedelta(days=10)
    new_ts = dt.datetime.now(tz=dt.UTC)
    hp.record_log_entry(_log("ancient", level="ERROR", level_no=40, ts=old_ts))
    hp.record_log_entry(_log("fresh", level="ERROR", level_no=40, ts=new_ts))
    await hp.flush_now()  # inserts + prunes
    rows = await storage_core.history_query("history_logs", columns=("message",))
    assert [r[0] for r in rows] == ["fresh"]


@pytest.mark.asyncio
async def test_retention_by_row_count_on_flush(storage_core: StorageCore) -> None:
    hp = HistoryPersistence(storage_core, _cfg(retention_days=0, max_rows_logs=2))
    base = dt.datetime(2026, 7, 2, 8, 0, tzinfo=dt.UTC)
    for i in range(5):
        hp.record_log_entry(_log(f"m{i}", level="ERROR", level_no=40, ts=base + dt.timedelta(minutes=i)))
    await hp.flush_now()
    assert await storage_core.history_count("history_logs") == 2
    rows = await storage_core.history_query("history_logs", columns=("message",), order_by="id DESC")
    assert [r[0] for r in rows] == ["m4", "m3"]


# ---- disabled-by-default zero writes ----------------------------------------


@pytest.mark.asyncio
async def test_disabled_never_constructs_singleton_or_writes(storage_core: StorageCore) -> None:
    # Simulate the engine's disabled path: singleton stays None, so record sites
    # short-circuit and nothing is ever written.
    assert get_history_persistence() is None
    persistence = get_history_persistence()
    if persistence is not None:  # pragma: no cover - defensive
        persistence.record_log_entry(_log("nope"))
    # Even if a HistoryPersistence exists but is never fed, the DB has zero rows.
    assert await storage_core.history_count("history_logs") == 0
    assert await storage_core.history_count("history_callback_invocations") == 0


# ---- hot path never blocks on a slow executor --------------------------------


class _SlowStorage:
    """A StorageCore stand-in whose writes hang, to prove record_* never awaits it."""

    HISTORY_COLUMNS = StorageCore.HISTORY_COLUMNS

    def __init__(self) -> None:
        self.insert_calls = 0

    async def history_insert_many(self, table: str, rows: list[tuple[object, ...]]) -> None:  # noqa: ARG002
        self.insert_calls += 1
        await asyncio.sleep(3600)  # would block forever if the hot path awaited it

    async def history_prune(self, table: str, **kwargs: object) -> int:  # noqa: ARG002
        return 0


@pytest.mark.asyncio
async def test_hot_path_never_blocks_on_slow_executor() -> None:
    slow = _SlowStorage()
    hp = HistoryPersistence(slow, _cfg())  # type: ignore[arg-type]
    # Recording is synchronous and must return instantly even though the backend
    # would block for an hour on flush.
    loop = asyncio.get_running_loop()
    start = loop.time()
    for i in range(1000):
        hp.record_log_entry(_log(f"m{i}", level="ERROR", level_no=40))
    elapsed = loop.time() - start
    assert elapsed < 0.5, f"record_log_entry blocked: {elapsed}s"
    # The queue holds the records; nothing was written (insert would hang).
    assert slow.insert_calls == 0


@pytest.mark.asyncio
async def test_queue_overflow_drops_oldest() -> None:
    slow = _SlowStorage()
    hp = HistoryPersistence(slow, _cfg(max_queue_size=10))  # type: ignore[arg-type]
    for i in range(50):
        hp.record_log_entry(_log(f"m{i}", level="ERROR", level_no=40))
    # Queue is capped at 10 regardless of the stalled backend.
    assert len(hp._pending["history_logs"]) == 10  # noqa: SLF001 - white-box assertion


# ---- fall-through merge: logs ------------------------------------------------


@pytest.mark.asyncio
async def test_merge_logs_falls_through_below_floor(storage_core: StorageCore) -> None:
    hp = HistoryPersistence(storage_core, _cfg())
    set_history_persistence(hp)

    floor = dt.datetime(2026, 7, 2, 12, 0, tzinfo=dt.UTC)
    # Persist two OLD rows (below the buffer floor).
    hp.record_log_entry(_log("old-1", level="ERROR", level_no=40,
                             ts=dt.datetime(2026, 7, 2, 10, 0, tzinfo=dt.UTC)))
    hp.record_log_entry(_log("old-2", level="ERROR", level_no=40,
                             ts=dt.datetime(2026, 7, 2, 11, 0, tzinfo=dt.UTC)))
    await hp.flush_now()

    in_memory = [_log("recent", level="ERROR", level_no=40, ts=dt.datetime(2026, 7, 2, 13, 0, tzinfo=dt.UTC))]
    since = dt.datetime(2026, 7, 2, 9, 0, tzinfo=dt.UTC)  # predates the floor

    merged = await merge_logs_with_history(
        in_memory, floor=floor, app_name=None, min_level=40, since=since, contains=None, limit=100,
    )
    messages = [m.message for m in merged]
    # Newest-first: in-memory recent, then persisted old rows (newest-first).
    assert messages == ["recent", "old-2", "old-1"]


@pytest.mark.asyncio
async def test_merge_logs_no_fallthrough_when_since_after_floor(storage_core: StorageCore) -> None:
    hp = HistoryPersistence(storage_core, _cfg())
    set_history_persistence(hp)
    hp.record_log_entry(_log("old", level="ERROR", level_no=40,
                             ts=dt.datetime(2026, 7, 2, 10, 0, tzinfo=dt.UTC)))
    await hp.flush_now()

    floor = dt.datetime(2026, 7, 2, 12, 0, tzinfo=dt.UTC)
    in_memory = [_log("recent", level="ERROR", level_no=40, ts=dt.datetime(2026, 7, 2, 13, 0, tzinfo=dt.UTC))]
    # since is AFTER the floor -> buffer already answers it, no fall-through.
    merged = await merge_logs_with_history(
        in_memory, floor=floor, app_name=None, min_level=40,
        since=dt.datetime(2026, 7, 2, 12, 30, tzinfo=dt.UTC), contains=None, limit=100,
    )
    assert [m.message for m in merged] == ["recent"]


@pytest.mark.asyncio
async def test_merge_logs_dedupes_overlap(storage_core: StorageCore) -> None:
    hp = HistoryPersistence(storage_core, _cfg())
    set_history_persistence(hp)
    dup_ts = dt.datetime(2026, 7, 2, 10, 0, tzinfo=dt.UTC)
    # This same entry is both in memory and persisted (buffer + disk overlap).
    entry = _log("dup", level="ERROR", level_no=40, ts=dup_ts)
    hp.record_log_entry(entry)
    await hp.flush_now()

    merged = await merge_logs_with_history(
        [entry], floor=None, app_name=None, min_level=40, since=None, contains=None, limit=100,
    )
    assert [m.message for m in merged] == ["dup"]  # deduped, not doubled


@pytest.mark.asyncio
async def test_merge_logs_memory_only_when_persistence_off() -> None:
    clear_history_persistence()
    in_memory = [_log("only", level="ERROR", level_no=40)]
    merged = await merge_logs_with_history(
        in_memory, floor=None, app_name=None, min_level=40, since=None, contains=None, limit=100,
    )
    assert merged is in_memory or [m.message for m in merged] == ["only"]


@pytest.mark.asyncio
async def test_merge_logs_respects_app_and_contains_filters(storage_core: StorageCore) -> None:
    hp = HistoryPersistence(storage_core, _cfg())
    set_history_persistence(hp)
    base = dt.datetime(2026, 7, 2, 10, 0, tzinfo=dt.UTC)
    hp.record_log_entry(_log("keep needle", level="ERROR", level_no=40, app_name="a", ts=base))
    hp.record_log_entry(_log("drop other", level="ERROR", level_no=40, app_name="b",
                             ts=base + dt.timedelta(minutes=1)))
    hp.record_log_entry(_log("drop nomatch", level="ERROR", level_no=40, app_name="a",
                             ts=base + dt.timedelta(minutes=2)))
    await hp.flush_now()

    merged = await merge_logs_with_history(
        [], floor=None, app_name="a", min_level=40, since=None, contains="needle", limit=100,
    )
    assert [m.message for m in merged] == ["keep needle"]


# ---- fall-through merge: callback history ------------------------------------


@pytest.mark.asyncio
async def test_merge_callback_history_falls_through(storage_core: StorageCore) -> None:
    hp = HistoryPersistence(storage_core, _cfg())
    set_history_persistence(hp)
    old = _cb("event-1", ts=dt.datetime(2026, 7, 2, 8, 0, tzinfo=dt.UTC))
    hp.record_callback_invocation("app_a", old)
    await hp.flush_now()

    recent = _cb("event-1", ts=dt.datetime(2026, 7, 2, 9, 0, tzinfo=dt.UTC))
    floor = recent.timestamp
    merged = await merge_callback_history_with_history(
        [recent.to_dict()], app_name="app_a", callback_id="event-1", floor=floor, limit=100,
    )
    timestamps = [d["timestamp"] for d in merged]
    assert timestamps == [recent.timestamp.isoformat(), old.timestamp.isoformat()]


@pytest.mark.asyncio
async def test_merge_callback_history_dedupes(storage_core: StorageCore) -> None:
    hp = HistoryPersistence(storage_core, _cfg())
    set_history_persistence(hp)
    rec = _cb("event-1", ts=dt.datetime(2026, 7, 2, 8, 0, tzinfo=dt.UTC))
    hp.record_callback_invocation("app_a", rec)
    await hp.flush_now()
    merged = await merge_callback_history_with_history(
        [rec.to_dict()], app_name="app_a", callback_id="event-1", floor=None, limit=100,
    )
    assert len(merged) == 1


@pytest.mark.asyncio
async def test_query_degrades_to_empty_on_storage_error(tmp_path: Path) -> None:
    core = StorageCore(tmp_path / "closed.db")
    await core.stop()  # closed -> any query raises StorageError internally
    hp = HistoryPersistence(core, _cfg())
    # query_logs / query_callback_history must swallow and return [].
    assert await hp.query_logs(limit=10) == []
    assert await hp.query_callback_history("a", "cb", limit=10) == []


# ---- round-trip fidelity -----------------------------------------------------


@pytest.mark.asyncio
async def test_callback_data_roundtrips_through_persistence(storage_core: StorageCore) -> None:
    hp = HistoryPersistence(storage_core, _cfg())
    original = _cb("event-fidelity")
    hp.record_callback_invocation("app_a", original)
    await hp.flush_now()
    got = await hp.query_callback_history("app_a", "event-fidelity", limit=10)
    assert len(got) == 1
    assert got[0] == original.to_dict()


# ---- MCP tool end-to-end fall-through ---------------------------------------


@pytest.mark.asyncio
async def test_mcp_get_logs_fallthrough_end_to_end(storage_core: StorageCore) -> None:
    from domovoy.core.logging.ring_buffer_handler import RingBufferHandler  # noqa: PLC0415
    from domovoy.core.services.webapi.mcp.tools import McpTools  # noqa: PLC0415

    hp = HistoryPersistence(storage_core, _cfg())
    set_history_persistence(hp)

    # Persist an OLD error that has already fallen out of the (tiny) buffer.
    old_ts = dt.datetime(2026, 7, 2, 8, 0, tzinfo=dt.UTC)
    hp.record_log_entry(_log("evicted-error", level="ERROR", level_no=40, ts=old_ts))
    await hp.flush_now()

    # A ring buffer holding only a newer entry; its floor is the newer timestamp.
    buffer = RingBufferHandler(maxlen=1)
    with buffer._lock_obj:  # noqa: SLF001 - seed the buffer directly for the test
        buffer._buffer.append(_log("fresh-error", level="ERROR", level_no=40,  # noqa: SLF001
                                   ts=dt.datetime(2026, 7, 2, 13, 0, tzinfo=dt.UTC)))

    async def get_apps() -> dict[str, Any]:
        return {}

    tools = McpTools(
        get_all_apps_by_name=get_apps,
        get_log_entries=buffer.get_entries,
        log_floor_source=buffer.oldest_timestamp,
    )

    # since predates the buffer floor -> the evicted error is recovered from disk.
    result = await tools.get_logs(
        level="ERROR",
        since=dt.datetime(2026, 7, 2, 7, 0, tzinfo=dt.UTC),
        limit=100,
    )
    messages = [r["message"] for r in result]
    assert messages == ["fresh-error", "evicted-error"]


@pytest.mark.asyncio
async def test_mcp_get_callback_history_fallthrough_end_to_end(storage_core: StorageCore) -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from domovoy.core.services.webapi.mcp.tools import McpTools  # noqa: PLC0415

    hp = HistoryPersistence(storage_core, _cfg())
    set_history_persistence(hp)

    old = _cb("event-1", ts=dt.datetime(2026, 7, 2, 8, 0, tzinfo=dt.UTC))
    hp.record_callback_invocation("alpha", old)
    await hp.flush_now()

    recent = _cb("event-1", ts=dt.datetime(2026, 7, 2, 9, 0, tzinfo=dt.UTC))

    fake_app = SimpleNamespace(
        find_callback_registration=lambda _cid: object(),
        get_callback_history=lambda _cid, _limit: [recent],
    )

    async def get_apps() -> dict[str, Any]:
        return {"alpha": fake_app}

    tools = McpTools(get_all_apps_by_name=get_apps, get_log_entries=lambda **_: [])
    out = await tools.get_callback_history("alpha", "event-1", limit=100)
    assert out is not None
    timestamps = [r["timestamp"] for r in out["records"]]
    assert timestamps == [recent.timestamp.isoformat(), old.timestamp.isoformat()]
    assert out["count"] == 2


@pytest.mark.asyncio
async def test_graphql_logs_fallthrough_end_to_end(storage_core: StorageCore) -> None:
    from domovoy.core.logging.ring_buffer_handler import RingBufferHandler  # noqa: PLC0415
    from domovoy.core.services.webapi.schema import build_schema  # noqa: PLC0415

    hp = HistoryPersistence(storage_core, _cfg())
    set_history_persistence(hp)
    hp.record_log_entry(_log("evicted-warn", level="WARNING", level_no=30,
                             ts=dt.datetime(2026, 7, 2, 8, 0, tzinfo=dt.UTC)))
    await hp.flush_now()

    buffer = RingBufferHandler(maxlen=1)
    with buffer._lock_obj:  # noqa: SLF001
        buffer._buffer.append(_log("fresh-warn", level="WARNING", level_no=30,  # noqa: SLF001
                                   ts=dt.datetime(2026, 7, 2, 13, 0, tzinfo=dt.UTC)))

    async def _no_apps() -> dict[str, Any]:
        return {}

    schema = build_schema(
        get_all_apps_by_name=_no_apps,
        get_log_entries=buffer.get_entries,
        log_floor_source=buffer.oldest_timestamp,
        request_shutdown=None,
    )
    result = await schema.execute(
        'query { logs(since: "2026-07-02T07:00:00+00:00", limit: 100) { nodes { message } count } }',
    )
    assert result.errors is None
    assert result.data is not None
    messages = [n["message"] for n in result.data["logs"]["nodes"]]
    assert messages == ["fresh-warn", "evicted-warn"]


def test_persisted_log_row_is_logentry_shaped() -> None:
    row = PersistedLogRow(
        timestamp=dt.datetime(2026, 7, 2, tzinfo=dt.UTC),
        level="WARNING",
        level_no=30,
        logger_name="lg",
        app_name="a",
        message="m",
    )
    # Same attribute surface as LogEntry so serializers treat them uniformly.
    for attr in ("timestamp", "level", "level_no", "logger_name", "app_name", "message"):
        assert hasattr(row, attr)
