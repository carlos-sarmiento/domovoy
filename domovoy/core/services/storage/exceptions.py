from __future__ import annotations

from domovoy.core.errors import DomovoyError


class StorageError(DomovoyError):
    """Raised for any failure of the ``self.storage`` plugin.

    Covers backend failures (SQLite errors, disk problems) and serialization
    failures (non-JSON-serializable values, undecodable stored blobs). A single
    error type is used so the existing callback exception instrumentation logs
    them usefully. Storage failures surface on the awaiting call; they never
    corrupt engine state or crash the owning app — the app simply sees the raised
    :class:`StorageError`.
    """


class StorageSerializationError(StorageError):
    """Raised when a value cannot be serialized to / deserialized from storage.

    A subclass of :class:`StorageError` so callers can catch either the broad
    ``StorageError`` or specifically the serialization variant. Used both for
    non-JSON-serializable ``set`` values and for stored blobs that cannot be
    decoded back into the requested type.
    """
