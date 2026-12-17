"""Optional durable run/log history.

This package holds the ``HistoryPersistence`` write-behind service that appends
callback invocations, reload events, watchdog restarts, and WARNING+ log entries
to the engine-owned SQLite database (``StorageCore``), plus the module-level
singleton accessor the record sites and query paths use.
"""

from domovoy.core.services.history.persistence import (
    HistoryPersistence,
    PersistedLogRow,
    clear_history_persistence,
    get_history_persistence,
    merge_callback_history_with_history,
    merge_logs_with_history,
    set_history_persistence,
)

__all__ = [
    "HistoryPersistence",
    "PersistedLogRow",
    "clear_history_persistence",
    "get_history_persistence",
    "merge_callback_history_with_history",
    "merge_logs_with_history",
    "set_history_persistence",
]
