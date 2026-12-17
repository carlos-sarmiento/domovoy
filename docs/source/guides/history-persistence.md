# Persistent Run/Log History

Domovoy's callback-invocation history, hot-reload events, watchdog restart
records, and the log ring buffer all live **in memory** by default. They are
bounded and reset on every engine restart. That is fine for "what happened in
the last few minutes", but it cannot answer "did the 3am backup automation run
last night?" after an overnight restart or a busy log buffer that has since
rotated.

Persistent run/log history is an **opt-in** SQLite sink that durably records
that operational data so it survives restarts, with configurable retention. It
reuses the same engine-owned database that backs the [storage
plugin](storage.md) — no second database file is opened.

## What gets persisted

When enabled, four kinds of records are appended to the storage database:

| Record               | Source                     | Table                          |
| -------------------- | -------------------------- | ------------------------------ |
| Callback invocations | callback instrumentation   | `history_callback_invocations` |
| Reload events        | hot reload                 | `history_reload_events`        |
| Watchdog restarts    | watchdog                   | `history_watchdog_restarts`    |
| WARNING+ log entries | The log ring buffer        | `history_logs`                 |

Log entries are persisted only at or above `log_min_level` (default `WARNING`)
— the noisy DEBUG/INFO firehose stays in memory only.

## Zero-footprint default

Persistence is **disabled by default**. When off, nothing is constructed and no
rows are ever written — the engine behaves exactly as it did before this feature.
Turn it on with a top-level `history_persistence` block:

```yaml
history_persistence:
  enabled: true # default false; opt-in
  flush_interval_seconds: 5.0 # write-behind flush cadence (also prunes retention)
  max_queue_size: 20000 # max records buffered in memory before a flush
  retention_days: 30 # prune rows older than this (0 disables age pruning)
  max_rows_callback_invocations: 100000 # per-table row cap (0 disables)
  max_rows_reload_events: 5000
  max_rows_watchdog_restarts: 5000
  max_rows_logs: 200000
  log_min_level: WARNING # minimum log level persisted
```

The storage database location is controlled by the separate `storage`
block (`storage.database_path`, default `/var/lib/domovoy/domovoy.db`).

## How it works

The sections below explain the persistence flow.

### Write-behind, never blocks the hot path

Recording is on the callback hot path, the reload pipeline, and every log emit —
none of these may block on SQLite. So the record sites only **enqueue** into an
in-memory buffer (an O(1) append under a short lock). A background task drains
the queue into the database every `flush_interval_seconds`. Even a
pathologically slow storage backend cannot stall a callback, a reload, or a log
line; at worst records wait in the queue for the next flush.

The queue is bounded at `max_queue_size`. Under a stalled backend the oldest
queued records are dropped (with a throttled WARNING) so memory can never grow
without bound.

On a clean shutdown the flush loop stops and performs one final drain, so
records buffered since the last cycle are not lost.

### Retention

Each flush also prunes, by **both**:

- **Age** — rows older than `retention_days` are deleted (0 disables).
- **Row count** — each table is trimmed to its `max_rows_*` cap, keeping the
  newest rows (0 disables that table's cap).

Whichever prunes more wins; both bounds are applied every cycle.

### Failure isolation

Every SQLite error is caught, logged, and dropped. A backend problem never
crashes instrumentation, the reload pipeline, or a query — queries simply
degrade to memory-only results.

## Fall-through queries

The in-memory ring buffer holds only the most recent entries. When you query
logs or callback history with a `since` (or `before`) that predates what the
buffer still holds, the query **falls through** to the persistent store and
merges in the durable rows below the buffer floor.

This applies to:

- The GraphQL `logs(since: ..., level: ..., limit: ...)` query.
- The MCP `get_logs(since=..., ...)` tool.
- The MCP `get_callback_history(app_name, callback_id, limit)` tool.

Semantics:

- Results are **newest-first**. In-memory entries (the most recent) come first;
  persisted fall-through rows (older, below the buffer floor) are appended after
  them, themselves newest-first.
- Overlap between the buffer and the store is **deduped** — logs on
  `(timestamp, logger_name, message)`, callback history on
  `(timestamp, callback_id, outcome)` — so an entry that is both in memory and
  on disk appears once.
- When persistence is disabled, or `since` is newer than the buffer floor (the
  buffer already answers the query), no fall-through happens.
- If a persistent read fails, the query degrades to the in-memory result only.

## Example

Enable persistence, then after an overnight restart ask an MCP agent (or the
GraphQL API) for warnings since yesterday evening — entries that have long since
rotated out of the in-memory buffer are recovered from disk:

```graphql
query {
  logs(since: "2026-07-02T22:00:00Z", level: WARNING, limit: 200) {
    count
    nodes {
      timestamp
      level
      appName
      message
    }
  }
}
```

## Key source files

- `domovoy/core/services/history/persistence.py`: `HistoryPersistence`
  (write-behind service), the module singleton, and the fall-through merge
  helpers
- `domovoy/core/services/storage/core.py`: the `history_*` tables and the
  `history_insert_many` / `history_query` / `history_prune` primitives
- `domovoy/core/logging/ring_buffer_handler.py`: the durable-history sink hook
  and `oldest_timestamp()` buffer floor
- `domovoy/core/configuration.py`: `HistoryPersistenceConfig`
- `domovoy/core/engine/engine.py`: construction, start/stop of the flush loop,
  and the reload record site
- `tests/test_history_persistence.py`: full coverage (persist + restart
  survival, retention by age + size, fall-through merge incl. dedupe, hot-path
  non-blocking, disabled-by-default zero writes)

```text
```
