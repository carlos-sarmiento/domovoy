from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from serde import deserialize, serialize

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.services.secrets.secret_ref import SecretRef
from domovoy.core.services.storage import StorageCore
from domovoy.core.services.storage.exceptions import (
    StorageError,
    StorageSerializationError,
)
from domovoy.plugins.storage import SeriesPoint, StoragePlugin

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path


@deserialize
@serialize
@dataclass
class IrrigationState:
    last_run: str | None = None
    skipped_days: int = 0
    zones: list[str] = field(default_factory=list)


def _make_wrapper(app_name: str) -> AppWrapper:
    return AppWrapper(
        config=MagicMock(),
        app_name=app_name,
        filepath=f"/test/{app_name}.py",
        module_name="test_module",
        class_name="TestApp",
        status=AppStatus.RUNNING,
        logging_config_name="test",
        app_name_for_logs=f"TestApp.{app_name}",
    )


@pytest.fixture
async def storage_core(tmp_path: Path) -> AsyncIterator[StorageCore]:
    core = StorageCore(tmp_path / "storage.db")
    try:
        yield core
    finally:
        await core.stop()


def _plugin(core: StorageCore, app_name: str = "app_a") -> StoragePlugin:
    return StoragePlugin("storage", _make_wrapper(app_name), core)


# ---- KV roundtrip incl. types ------------------------------------------------


@pytest.mark.asyncio
async def test_kv_roundtrip_primitive_types(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core)

    await storage.set("count", 0)
    await storage.set("name", "living_room")
    await storage.set("ratio", 1.5)
    await storage.set("flag", value=True)
    await storage.set("none_value", None)
    await storage.set("mylist", [1, 2, 3])
    await storage.set("mydict", {"a": 1, "nested": {"b": 2}})

    assert await storage.get("count") == 0
    assert await storage.get("name") == "living_room"
    assert await storage.get("ratio") == 1.5
    assert await storage.get("flag") is True
    assert await storage.get("none_value") is None
    assert await storage.get("mylist") == [1, 2, 3]
    assert await storage.get("mydict") == {"a": 1, "nested": {"b": 2}}


@pytest.mark.asyncio
async def test_get_default_when_absent(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core)

    # No default -> None
    assert await storage.get("missing") is None
    # Explicit default returned when absent
    assert await storage.get("missing", default=42) == 42
    # Default is NOT returned once a real (even falsy) value exists
    await storage.set("run_count", 0)
    assert await storage.get("run_count", default=99) == 0


@pytest.mark.asyncio
async def test_set_overwrites(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core)
    await storage.set("k", "first")
    await storage.set("k", "second")
    assert await storage.get("k") == "second"


@pytest.mark.asyncio
async def test_delete_contains_keys_clear(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core)
    await storage.set("a", 1)
    await storage.set("b", 2)
    await storage.set("c", 3)

    assert await storage.contains("a") is True
    assert await storage.contains("zzz") is False
    assert await storage.keys() == ["a", "b", "c"]

    assert await storage.delete("b") is True
    assert await storage.delete("b") is False  # already gone
    assert await storage.contains("b") is False
    assert await storage.keys() == ["a", "c"]

    removed = await storage.clear()
    assert removed == 2
    assert await storage.keys() == []


@pytest.mark.asyncio
async def test_typed_roundtrip(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core)

    state = IrrigationState(last_run="2026-01-01T10:00:00", skipped_days=3, zones=["z1", "z2"])
    await storage.set_typed("state", state)

    loaded = await storage.get_typed("state", IrrigationState)
    assert loaded == state
    assert loaded is not None
    assert loaded.skipped_days == 3
    assert loaded.zones == ["z1", "z2"]


@pytest.mark.asyncio
async def test_typed_default_when_absent(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core)
    fallback = IrrigationState(skipped_days=99)
    assert await storage.get_typed("missing", IrrigationState) is None
    assert await storage.get_typed("missing", IrrigationState, default=fallback) == fallback


# ---- per-app namespacing isolation ------------------------------------------


@pytest.mark.asyncio
async def test_apps_do_not_collide(storage_core: StorageCore) -> None:
    app_a = _plugin(storage_core, "app_a")
    app_b = _plugin(storage_core, "app_b")

    await app_a.set("shared_key", "value_from_a")
    await app_b.set("shared_key", "value_from_b")

    assert await app_a.get("shared_key") == "value_from_a"
    assert await app_b.get("shared_key") == "value_from_b"

    # Clearing one app leaves the other untouched.
    await app_a.clear()
    assert await app_a.get("shared_key") is None
    assert await app_b.get("shared_key") == "value_from_b"


@pytest.mark.asyncio
async def test_scoped_namespaces_isolated(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core, "multi")
    zone1 = storage.scoped("zone1")
    zone2 = storage.scoped("zone2")

    await zone1.set("active", value=True)
    await zone2.set("active", value=False)
    await storage.set("active", value=None)

    assert await zone1.get("active") is True
    assert await zone2.get("active") is False
    assert await storage.get("active") is None

    # Same scope name shares state.
    zone1_again = storage.scoped("zone1")
    assert await zone1_again.get("active") is True


@pytest.mark.asyncio
async def test_scoped_requires_name(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core)
    with pytest.raises(StorageError):
        storage.scoped("")


# ---- persistence across simulated restart -----------------------------------


@pytest.mark.asyncio
async def test_persistence_across_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "persist.db"

    core1 = StorageCore(db_path)
    storage1 = StoragePlugin("storage", _make_wrapper("persist_app"), core1)
    await storage1.set("run_count", 7)
    await storage1.set_typed("state", IrrigationState(skipped_days=4))
    await storage1.record("watts", 100)
    await core1.stop()  # simulate engine shutdown

    # Fresh core over the same file simulates a restart / hot reload.
    core2 = StorageCore(db_path)
    storage2 = StoragePlugin("storage", _make_wrapper("persist_app"), core2)
    try:
        assert await storage2.get("run_count") == 7
        loaded = await storage2.get_typed("state", IrrigationState)
        assert loaded is not None
        assert loaded.skipped_days == 4
        points = await storage2.series("watts")
        assert [p.value for p in points] == [100]
    finally:
        await core2.stop()


# ---- time-series record + query ---------------------------------------------


@pytest.mark.asyncio
async def test_series_record_and_query(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core, "series_app")
    base = datetime(2026, 1, 1, 12, 0, 0).astimezone()

    for i in range(5):
        await storage.record("watts", i * 10, timestamp=base + timedelta(minutes=i))

    points = await storage.series("watts")
    assert len(points) == 5
    assert all(isinstance(p, SeriesPoint) for p in points)
    assert [p.value for p in points] == [0, 10, 20, 30, 40]
    # Ordered ascending by timestamp
    assert points[0].timestamp < points[-1].timestamp


@pytest.mark.asyncio
async def test_series_range_and_limit(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core, "series_app")
    base = datetime(2026, 1, 1, 0, 0, 0).astimezone()
    for i in range(10):
        await storage.record("temp", i, timestamp=base + timedelta(hours=i))

    since = base + timedelta(hours=3)
    until = base + timedelta(hours=6)
    windowed = await storage.series("temp", since=since, until=until)
    assert [p.value for p in windowed] == [3, 4, 5, 6]

    limited = await storage.series("temp", limit=2)
    assert [p.value for p in limited] == [0, 1]


@pytest.mark.asyncio
async def test_series_range_filter_correct_across_mixed_offsets(storage_core: StorageCore) -> None:
    """Audit M-storage: records written with one UTC offset and queried with
    another must still filter chronologically. Before the UTC-normalization fix,
    ISO strings with different offsets were compared lexicographically and the
    range could return the wrong rows."""
    from datetime import UTC, timezone

    storage = _plugin(storage_core, "tz_series_app")

    # Same instant expressed three ways; write across offsets.
    base_utc = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    plus2 = timezone(timedelta(hours=2))
    minus5 = timezone(timedelta(hours=-5))

    await storage.record("t", "a", timestamp=base_utc)  # 12:00Z
    await storage.record("t", "b", timestamp=(base_utc + timedelta(hours=1)).astimezone(plus2))  # 13:00Z as 15:00+02
    await storage.record("t", "c", timestamp=(base_utc + timedelta(hours=2)).astimezone(minus5))  # 14:00Z as 09:00-05

    # Query window 12:30Z .. 13:30Z (expressed in a non-UTC offset) → only "b".
    since = (base_utc + timedelta(minutes=30)).astimezone(minus5)
    until = (base_utc + timedelta(minutes=90)).astimezone(plus2)
    windowed = await storage.series("t", since=since, until=until)
    assert [p.value for p in windowed] == ["b"]

    # Full series stays chronologically ordered regardless of write offset.
    allpts = await storage.series("t")
    assert [p.value for p in allpts] == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_series_default_timestamp(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core, "series_app")
    before = datetime.now().astimezone()
    await storage.record("events", "boom")
    after = datetime.now().astimezone()

    points = await storage.series("events")
    assert len(points) == 1
    assert before <= points[0].timestamp <= after
    assert points[0].value == "boom"


@pytest.mark.asyncio
async def test_series_isolated_per_app_and_scope(storage_core: StorageCore) -> None:
    app_a = _plugin(storage_core, "a")
    app_b = _plugin(storage_core, "b")
    await app_a.record("s", 1)
    await app_b.record("s", 2)

    assert [p.value for p in await app_a.series("s")] == [1]
    assert [p.value for p in await app_b.series("s")] == [2]

    scoped = app_a.scoped("sub")
    await scoped.record("s", 99)
    assert [p.value for p in await app_a.series("s")] == [1]
    assert [p.value for p in await scoped.series("s")] == [99]


# ---- concurrent writes -------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_writes_are_serialized(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core, "concurrent")

    async def writer(key: str, count: int) -> None:
        for i in range(count):
            await storage.set(key, i)

    # Many overlapping writers across different keys; the single-thread executor
    # serializes them, so no write is lost or corrupted.
    await asyncio.gather(*[writer(f"key_{k}", 20) for k in range(10)])

    for k in range(10):
        assert await storage.get(f"key_{k}") == 19
    assert len(await storage.keys()) == 10


@pytest.mark.asyncio
async def test_concurrent_series_records_all_land(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core, "concurrent_series")

    async def recorder(n: int) -> None:
        await storage.record("s", n)

    await asyncio.gather(*[recorder(n) for n in range(50)])
    points = await storage.series("s")
    assert len(points) == 50
    assert sorted(p.value for p in points) == list(range(50))


# ---- failure paths -----------------------------------------------------------


@pytest.mark.asyncio
async def test_non_serializable_value_raises(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core)

    class NotSerializable:
        pass

    with pytest.raises(StorageSerializationError):
        await storage.set("bad", NotSerializable())

    # Nothing was persisted.
    assert await storage.contains("bad") is False


@pytest.mark.asyncio
async def test_secret_ref_is_refused(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core)
    ref = SecretRef("api_key")

    with pytest.raises(StorageSerializationError):
        await storage.set("token", ref)
    with pytest.raises(StorageSerializationError):
        await storage.record("secrets", ref)

    # Ensure no secret-derived value leaked into the store.
    assert await storage.contains("token") is False


@pytest.mark.asyncio
async def test_operations_after_shutdown_raise(tmp_path: Path) -> None:
    core = StorageCore(tmp_path / "shutdown.db")
    storage = StoragePlugin("storage", _make_wrapper("shutdown_app"), core)
    await storage.set("k", 1)
    await core.stop()

    with pytest.raises(StorageError):
        await storage.get("k")


@pytest.mark.asyncio
async def test_get_typed_bad_payload_raises(storage_core: StorageCore) -> None:
    storage = _plugin(storage_core)
    # Store a dict whose field has an incompatible type for the dataclass
    # (skipped_days should be int). serde raises on the type mismatch, which the
    # plugin wraps in StorageSerializationError.
    await storage.set("state", {"skipped_days": "not-an-int"})
    with pytest.raises(StorageSerializationError):
        await storage.get_typed("state", IrrigationState)


@pytest.mark.asyncio
async def test_stop_is_idempotent(tmp_path: Path) -> None:
    core = StorageCore(tmp_path / "idem.db")
    storage = StoragePlugin("storage", _make_wrapper("idem"), core)
    await storage.set("k", 1)
    await core.stop()
    await core.stop()  # second stop must not raise
