from __future__ import annotations

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from domovoy.core.logging import get_logger
from domovoy.core.services.storage.exceptions import StorageError

if TYPE_CHECKING:
    from collections.abc import Callable

_logger = get_logger(__name__)


def _to_utc_iso(dt: datetime) -> str:
    """Serialize a datetime to a UTC ISO-8601 string for storage/comparison.

    Series timestamps are compared lexicographically in SQL. ISO strings with
    differing UTC offsets do NOT sort chronologically as text, so range filters
    (``since``/``until``) could silently return wrong rows across DST or
    multi-timezone deployments. Normalizing everything to UTC before storing and
    before comparing makes the textual order match the chronological order. A
    naive datetime is interpreted as local time.
    """
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.astimezone(UTC).isoformat()

# Schema version for the engine-owned storage DB. Bumped when the table layout
# changes so future migrations have a version to branch on. Stored in the
# `schema_meta` table.
#
# v2: added the four `history_*` tables for persistent run/log
# history. All additions use CREATE TABLE IF NOT EXISTS, so an existing v1 DB
# gains the tables transparently on next open — no destructive migration.
_SCHEMA_VERSION = 2


class StorageCore:
    """Engine-owned owner of the single SQLite database file.

    One database file is shared across every app. All access goes through a
    dedicated **single-worker** ``ThreadPoolExecutor`` so that:

    - No SQLite call ever runs on the asyncio event loop (writes/reads never
      block it).
    - Every DB operation is serialized onto one thread, which both satisfies
      SQLite's single-connection-per-thread rule and gives us free
      serialization of concurrent writes without
      per-app locks.

    Backend choice: stdlib ``sqlite3`` via ``run_in_executor`` rather than
    ``aiosqlite``. This avoids adding a dependency for behaviour we get for free
    from a single-thread executor, and keeps the connection lifecycle fully
    engine-owned so hot reload cannot leak or double-close it.

    The schema is deliberately generic: a namespaced KV table plus an append-only
    series table today, with room for additional table sets (e.g. the
    persistent run/log history) to be added alongside without touching app code.
    """

    __executor: ThreadPoolExecutor
    __connection: sqlite3.Connection | None
    __db_path: Path
    __closed: bool

    def __init__(self, db_path: str | Path) -> None:
        self.__db_path = Path(db_path)
        self.__connection = None
        self.__closed = False
        # A single worker thread serializes all DB access (see class docstring).
        self.__executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="domovoy-storage",
        )
        # Guards lazy connection creation so a burst of first calls does not open
        # two connections. Held only briefly on the worker thread.
        self.__conn_lock = threading.Lock()

    # ---- lifecycle -------------------------------------------------------

    def _get_connection(self) -> sqlite3.Connection:
        """Return the shared connection, creating + migrating it on first use.

        Runs on the worker thread only.
        """
        if self.__closed:
            msg = "Storage service has been shut down; no further operations are allowed."
            raise StorageError(msg)

        with self.__conn_lock:
            if self.__connection is None:
                self.__connection = self.__open_and_migrate()
            return self.__connection

    def __open_and_migrate(self) -> sqlite3.Connection:
        # Real (non-in-memory) paths need their parent directory to exist.
        is_real_path = str(self.__db_path) != ":memory:"
        if is_real_path and self.__db_path.parent and not self.__db_path.parent.exists():
            self.__db_path.parent.mkdir(parents=True, exist_ok=True)

        # check_same_thread=False is safe here because access is serialized onto
        # the single executor worker; we never touch the connection from another
        # thread. WAL improves concurrency/durability characteristics for the
        # read-during-write case.
        connection = sqlite3.connect(
            str(self.__db_path),
            check_same_thread=False,
            isolation_level=None,  # autocommit; we manage transactions explicitly
        )
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA foreign_keys=ON")
        self.__create_schema(connection)
        return connection

    @staticmethod
    def __create_schema(connection: sqlite3.Connection) -> None:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS schema_meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS kv_store (
                app_name   TEXT NOT NULL,
                scope      TEXT NOT NULL,
                key        TEXT NOT NULL,
                value      TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (app_name, scope, key)
            );

            CREATE TABLE IF NOT EXISTS series (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                app_name   TEXT NOT NULL,
                scope      TEXT NOT NULL,
                series     TEXT NOT NULL,
                value      TEXT NOT NULL,
                ts         TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_series_lookup
                ON series (app_name, scope, series, ts);

            -- persistent run/log history. Each row carries an
            -- autoincrement `id` (stable insertion order / dedupe key), an ISO
            -- `ts` (queryable by `since`), a small set of indexed columns for
            -- cheap filtering, and a `data` JSON blob holding the full record's
            -- to_dict() so callers reconstruct the original object losslessly.
            CREATE TABLE IF NOT EXISTS history_callback_invocations (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                app_name    TEXT NOT NULL,
                callback_id TEXT NOT NULL,
                ts          TEXT NOT NULL,
                outcome     TEXT NOT NULL,
                data        TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_hist_cb_lookup
                ON history_callback_invocations (app_name, callback_id, ts);

            CREATE TABLE IF NOT EXISTS history_reload_events (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                reload_id INTEGER NOT NULL,
                ts        TEXT NOT NULL,
                outcome   TEXT NOT NULL,
                data      TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_hist_reload_ts
                ON history_reload_events (ts);

            CREATE TABLE IF NOT EXISTS history_watchdog_restarts (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                app_name TEXT NOT NULL,
                ts       TEXT NOT NULL,
                outcome  TEXT NOT NULL,
                data     TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_hist_watchdog_ts
                ON history_watchdog_restarts (app_name, ts);

            CREATE TABLE IF NOT EXISTS history_logs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ts          TEXT NOT NULL,
                level       TEXT NOT NULL,
                level_no    INTEGER NOT NULL,
                logger_name TEXT NOT NULL,
                app_name    TEXT,
                message     TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_hist_logs_ts
                ON history_logs (ts, level_no);
            """,
        )
        # Keep the recorded schema version current even on an existing DB that
        # was created at v1 (INSERT OR IGNORE would leave the old value).
        connection.execute(
            """
            INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?)
            ON CONFLICT (key) DO UPDATE SET value = excluded.value
            """,
            (str(_SCHEMA_VERSION),),
        )

    async def _run(self, fn: Callable[[sqlite3.Connection], object]) -> object:
        """Run ``fn(connection)`` on the storage worker thread.

        All SQLite exceptions are wrapped in :class:`StorageError` so callers
        only ever have to catch one type, and so a backend failure surfaces
        cleanly on the awaiting call without corrupting engine state.
        """
        loop = asyncio.get_running_loop()

        def _job() -> object:
            connection = self._get_connection()
            try:
                return fn(connection)
            except StorageError:
                raise
            except sqlite3.Error as e:
                msg = f"storage backend error: {e}"
                raise StorageError(msg) from e

        try:
            return await loop.run_in_executor(self.__executor, _job)
        except StorageError:
            raise
        except RuntimeError as e:
            # Executor already shut down (engine stopping): present as StorageError.
            msg = f"storage service unavailable: {e}"
            raise StorageError(msg) from e

    async def stop(self) -> None:
        """Close the connection and executor. Idempotent; called on engine stop."""
        if self.__closed:
            return
        self.__closed = True

        def _close() -> None:
            if self.__connection is not None:
                try:
                    self.__connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    _logger.warning("Failed to checkpoint WAL on storage shutdown")
                self.__connection.close()
                self.__connection = None

        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(self.__executor, _close)
        finally:
            self.__executor.shutdown(wait=True)

    # ---- KV operations ---------------------------------------------------

    async def kv_get(self, app_name: str, scope: str, key: str) -> str | None:
        def _job(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT value FROM kv_store WHERE app_name = ? AND scope = ? AND key = ?",
                (app_name, scope, key),
            ).fetchone()
            return None if row is None else row[0]

        return await self._run(_job)  # type: ignore[return-value]

    async def kv_set(self, app_name: str, scope: str, key: str, value: str) -> None:
        now = datetime.now().astimezone().isoformat()

        def _job(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO kv_store (app_name, scope, key, value, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (app_name, scope, key)
                DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (app_name, scope, key, value, now),
            )

        await self._run(_job)

    async def kv_delete(self, app_name: str, scope: str, key: str) -> bool:
        def _job(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                "DELETE FROM kv_store WHERE app_name = ? AND scope = ? AND key = ?",
                (app_name, scope, key),
            )
            return cursor.rowcount > 0

        return await self._run(_job)  # type: ignore[return-value]

    async def kv_contains(self, app_name: str, scope: str, key: str) -> bool:
        def _job(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT 1 FROM kv_store WHERE app_name = ? AND scope = ? AND key = ?",
                (app_name, scope, key),
            ).fetchone()
            return row is not None

        return await self._run(_job)  # type: ignore[return-value]

    async def kv_keys(self, app_name: str, scope: str) -> list[str]:
        def _job(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                "SELECT key FROM kv_store WHERE app_name = ? AND scope = ? ORDER BY key",
                (app_name, scope),
            ).fetchall()
            return [row[0] for row in rows]

        return await self._run(_job)  # type: ignore[return-value]

    async def kv_clear(self, app_name: str, scope: str) -> int:
        def _job(conn: sqlite3.Connection) -> int:
            cursor = conn.execute(
                "DELETE FROM kv_store WHERE app_name = ? AND scope = ?",
                (app_name, scope),
            )
            return cursor.rowcount

        return await self._run(_job)  # type: ignore[return-value]

    # ---- Series operations ----------------------------------------------

    async def series_record(
        self,
        app_name: str,
        scope: str,
        series: str,
        value: str,
        timestamp: datetime,
    ) -> None:
        ts = _to_utc_iso(timestamp)

        def _job(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO series (app_name, scope, series, value, ts) VALUES (?, ?, ?, ?, ?)",
                (app_name, scope, series, value, ts),
            )

        await self._run(_job)

    async def series_query(
        self,
        app_name: str,
        scope: str,
        series: str,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
    ) -> list[tuple[str, str]]:
        """Return ``(timestamp_iso, value_json)`` rows ordered by timestamp ascending."""
        clauses = ["app_name = ?", "scope = ?", "series = ?"]
        params: list[object] = [app_name, scope, series]
        if since is not None:
            clauses.append("ts >= ?")
            params.append(_to_utc_iso(since))
        if until is not None:
            clauses.append("ts <= ?")
            params.append(_to_utc_iso(until))

        where = " AND ".join(clauses)
        # ORDER BY ts, id so records sharing an identical timestamp keep insertion
        # order deterministically.
        query = f"SELECT ts, value FROM series WHERE {where} ORDER BY ts ASC, id ASC"  # noqa: S608
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)

        def _job(conn: sqlite3.Connection) -> list[tuple[str, str]]:
            rows = conn.execute(query, tuple(params)).fetchall()
            return [(row[0], row[1]) for row in rows]

        return await self._run(_job)  # type: ignore[return-value]

    # ---- history operations --------------------------------
    #
    # These back the persistent run/log history. They are intentionally generic
    # (batch insert of pre-built row tuples + a filtered query + a prune) so the
    # HistoryPersistence service owns all record<->row translation and this class
    # stays a thin SQLite wrapper. Column order per table is fixed by
    # HISTORY_COLUMNS below and shared with the caller.

    # Insertable columns per history table (excludes the autoincrement `id`).
    HISTORY_COLUMNS: dict[str, tuple[str, ...]] = {  # noqa: RUF012 - simple constant map
        "history_callback_invocations": ("app_name", "callback_id", "ts", "outcome", "data"),
        "history_reload_events": ("reload_id", "ts", "outcome", "data"),
        "history_watchdog_restarts": ("app_name", "ts", "outcome", "data"),
        "history_logs": ("ts", "level", "level_no", "logger_name", "app_name", "message"),
    }

    async def history_insert_many(self, table: str, rows: list[tuple[object, ...]]) -> None:
        """Batch-insert pre-built rows into a history table.

        ``rows`` are positional tuples matching :data:`HISTORY_COLUMNS` for the
        given ``table``. Runs as a single transaction on the storage worker so a
        full flush is one round trip.
        """
        columns = self.HISTORY_COLUMNS.get(table)
        if columns is None:
            msg = f"unknown history table: {table}"
            raise StorageError(msg)
        if not rows:
            return
        placeholders = ", ".join("?" for _ in columns)
        column_list = ", ".join(columns)
        sql = f"INSERT INTO {table} ({column_list}) VALUES ({placeholders})"  # noqa: S608 - table/columns from fixed map

        def _job(conn: sqlite3.Connection) -> None:
            conn.execute("BEGIN")
            try:
                conn.executemany(sql, rows)
                conn.execute("COMMIT")
            except sqlite3.Error:
                conn.execute("ROLLBACK")
                raise

        await self._run(_job)

    async def history_query(
        self,
        table: str,
        *,
        columns: tuple[str, ...],
        where: str = "",
        params: tuple[object, ...] = (),
        order_by: str = "ts DESC, id DESC",
        limit: int | None = None,
    ) -> list[tuple[object, ...]]:
        """Run a bounded SELECT against a history table and return raw rows.

        ``where``/``order_by`` are caller-built fragments over the fixed schema
        (never user input), so parameterised filtering stays the caller's job.
        """
        if table not in self.HISTORY_COLUMNS:
            msg = f"unknown history table: {table}"
            raise StorageError(msg)
        column_list = ", ".join(columns)
        sql = f"SELECT {column_list} FROM {table}"  # noqa: S608 - table/columns from fixed map
        if where:
            sql += f" WHERE {where}"
        if order_by:
            sql += f" ORDER BY {order_by}"
        query_params = list(params)
        if limit is not None:
            sql += " LIMIT ?"
            query_params.append(limit)

        def _job(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
            return list(conn.execute(sql, tuple(query_params)).fetchall())

        return await self._run(_job)  # type: ignore[return-value]

    async def history_prune(
        self,
        table: str,
        *,
        older_than_iso: str | None = None,
        max_rows: int | None = None,
    ) -> int:
        """Prune a history table by age and/or row count. Returns rows deleted.

        Age pruning deletes rows with ``ts < older_than_iso``. Count pruning
        keeps the newest ``max_rows`` by ``id`` and deletes the rest. Both may
        be applied in one call; the return value is the total deleted.
        """
        if table not in self.HISTORY_COLUMNS:
            msg = f"unknown history table: {table}"
            raise StorageError(msg)

        def _job(conn: sqlite3.Connection) -> int:
            deleted = 0
            if older_than_iso is not None:
                cursor = conn.execute(
                    f"DELETE FROM {table} WHERE ts < ?",  # noqa: S608 - table from fixed map
                    (older_than_iso,),
                )
                deleted += cursor.rowcount
            if max_rows is not None and max_rows > 0:
                cursor = conn.execute(
                    f"""
                    DELETE FROM {table}
                    WHERE id NOT IN (
                        SELECT id FROM {table} ORDER BY id DESC LIMIT ?
                    )
                    """,  # noqa: S608 - table from fixed map
                    (max_rows,),
                )
                deleted += cursor.rowcount
            return deleted

        return await self._run(_job)  # type: ignore[return-value]

    async def history_count(self, table: str) -> int:
        """Return the number of rows in a history table (test/introspection helper)."""
        if table not in self.HISTORY_COLUMNS:
            msg = f"unknown history table: {table}"
            raise StorageError(msg)

        def _job(conn: sqlite3.Connection) -> int:
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()  # noqa: S608 - table from fixed map
            return int(row[0]) if row else 0

        return await self._run(_job)  # type: ignore[return-value]
