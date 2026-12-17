from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, TypeVar, overload

import meteorjson
from serde import from_dict, to_dict
from serde.compat import SerdeError

from domovoy.core.services.secrets.secret_ref import SecretRef
from domovoy.core.services.storage.core import StorageCore
from domovoy.core.services.storage.exceptions import (
    StorageError,
    StorageSerializationError,
)
from domovoy.plugins.plugins import AppPlugin

if TYPE_CHECKING:
    from collections.abc import Sequence

    from domovoy.core.app_infra import AppWrapper

T = TypeVar("T")

# Sentinel distinguishing "no default supplied" from "default is None". When a
# key is absent and no default was given, ``get`` returns ``None``; when a
# default is supplied it is returned instead. The sentinel lets both behave
# correctly even when the caller's default is itself ``None``.
_NO_DEFAULT: Any = object()

# Default sub-namespace for an app that has not called ``scoped(...)``. Every
# app gets its own private KV/series space keyed by (app_name, scope); the
# default scope keeps single-instance apps simple.
_DEFAULT_SCOPE = "_default"


class StoragePlugin(AppPlugin):
    """App-facing persistent storage plugin (``self.storage``).

    Two deliberately small durable surfaces backed by the engine-owned SQLite
    database (see :class:`~domovoy.core.services.storage.core.StorageCore`):

    - **Key-value** (``get``/``set``/``delete``/``contains``/``keys``/``clear``
      and the typed ``get_typed``/``set_typed`` helpers) for durable app state
      that survives restarts and hot reloads.
    - **Append-only time-series** (``record``/``series``) for personal analytics
      such as "how long did the heat pump run each day".

    All data is namespaced per app automatically, so two apps cannot collide.
    Use :meth:`scoped` to carve a sub-namespace — useful for ``register_app``
    instances of the same class that must not share state (or that intentionally
    want to, by using the same scope name).

    Values must be JSON-serializable. Storing a non-serializable value (or a
    :class:`SecretRef`, which is refused so vault secrets are never persisted)
    raises :class:`StorageSerializationError`. Backend failures raise
    :class:`StorageError` on the awaiting call and never crash the app.
    """

    __storage: StorageCore
    __app_name: str
    __scope: str

    def __init__(
        self,
        name: str,
        wrapper: AppWrapper,
        storage_core: StorageCore,
        *,
        scope: str = _DEFAULT_SCOPE,
    ) -> None:
        super().__init__(name, wrapper)
        self.__storage = storage_core
        self.__app_name = wrapper.app_name
        self.__scope = scope

    def scoped(self, name: str) -> StoragePlugin:
        """Return a storage view isolated under sub-namespace ``name``.

        Two ``register_app`` instances of the same class can each call
        ``self.storage.scoped("zone1")`` / ``scoped("zone2")`` to keep their
        state separate, or share by using the same scope name. The returned
        plugin shares the same engine-owned backend; only the namespace differs.
        """
        if not name:
            msg = "scoped(name) requires a non-empty name"
            raise StorageError(msg)
        return StoragePlugin(
            self.name,
            self._wrapper,
            self.__storage,
            scope=name,
        )

    # ---- serialization helpers ------------------------------------------

    @staticmethod
    def __encode(value: Any) -> str:  # noqa: ANN401
        """Serialize a JSON-compatible value to a JSON string.

        Refuses :class:`SecretRef` explicitly so an accidentally-stored secret
        reference fails loudly instead of persisting anything derived from the
        vault. Non-serializable values raise
        :class:`StorageSerializationError`.
        """
        if isinstance(value, SecretRef):
            msg = (
                "Refusing to store a SecretRef in persistent storage; "
                "resolve it with .value at use-time instead of persisting the secret."
            )
            raise StorageSerializationError(msg)
        try:
            return meteorjson.dumps(value).decode("utf-8")
        except (TypeError, meteorjson.JSONEncodeError) as e:
            msg = f"value is not JSON-serializable: {e}"
            raise StorageSerializationError(msg) from e

    @staticmethod
    def __decode(raw: str) -> Any:  # noqa: ANN401
        try:
            return meteorjson.loads(raw)
        except meteorjson.JSONDecodeError as e:  # pragma: no cover - stored data is our own JSON
            msg = f"stored value could not be decoded: {e}"
            raise StorageSerializationError(msg) from e

    # ---- key-value API ---------------------------------------------------

    @overload
    async def get(self, key: str) -> Any: ...  # noqa: ANN401

    @overload
    async def get(self, key: str, *, default: T) -> Any | T: ...  # noqa: ANN401

    async def get(self, key: str, *, default: Any = _NO_DEFAULT) -> Any:
        """Return the stored value for ``key``, or ``default`` if absent.

        When the key is missing and no ``default`` is supplied, ``None`` is
        returned. Values round-trip through JSON, so plain ``dict``/``list``/
        ``str``/``int``/``float``/``bool``/``None`` come back unchanged.
        """
        raw = await self.__storage.kv_get(self.__app_name, self.__scope, key)
        if raw is None:
            return None if default is _NO_DEFAULT else default
        return self.__decode(raw)

    async def set(self, key: str, value: Any) -> None:  # noqa: ANN401
        """Persist ``value`` under ``key`` (JSON-serializable values only)."""
        encoded = self.__encode(value)
        await self.__storage.kv_set(self.__app_name, self.__scope, key, encoded)

    async def delete(self, key: str) -> bool:
        """Delete ``key``. Returns ``True`` if a value was removed."""
        return await self.__storage.kv_delete(self.__app_name, self.__scope, key)

    async def contains(self, key: str) -> bool:
        """Return whether ``key`` currently has a stored value."""
        return await self.__storage.kv_contains(self.__app_name, self.__scope, key)

    async def keys(self) -> list[str]:
        """Return all keys in this app's (scoped) namespace, sorted."""
        return await self.__storage.kv_keys(self.__app_name, self.__scope)

    async def clear(self) -> int:
        """Delete every key in this app's (scoped) namespace. Returns count removed."""
        return await self.__storage.kv_clear(self.__app_name, self.__scope)

    # ---- typed helpers ---------------------------------------------------

    async def get_typed(
        self,
        key: str,
        cls: type[T],
        *,
        default: T | None = None,
    ) -> T | None:
        """Return the stored value deserialized into pyserde dataclass ``cls``.

        Returns ``default`` when the key is absent. The value must have been
        stored with :meth:`set_typed` (or be a compatible plain dict).
        """
        raw = await self.__storage.kv_get(self.__app_name, self.__scope, key)
        if raw is None:
            return default
        payload = self.__decode(raw)
        try:
            return from_dict(cls, payload)
        except (SerdeError, TypeError, ValueError, KeyError) as e:
            msg = f"stored value for {key!r} could not be deserialized into {cls.__name__}: {e}"
            raise StorageSerializationError(msg) from e

    async def set_typed(self, key: str, value: Any) -> None:  # noqa: ANN401
        """Persist a pyserde dataclass ``value`` under ``key``."""
        if isinstance(value, SecretRef):
            msg = "Refusing to store a SecretRef in persistent storage."
            raise StorageSerializationError(msg)
        try:
            payload = to_dict(value)
        except (SerdeError, TypeError, ValueError) as e:
            msg = f"value could not be serialized: {e}"
            raise StorageSerializationError(msg) from e
        await self.set(key, payload)

    # ---- time-series API -------------------------------------------------

    async def record(
        self,
        series: str,
        value: Any,  # noqa: ANN401
        timestamp: datetime | None = None,
    ) -> None:
        """Append ``value`` to the named ``series`` (personal analytics).

        ``timestamp`` defaults to the current local time. ``value`` must be
        JSON-serializable. This is append-only; there is deliberately no
        retention policy or dashboard here (deliberate scope limit).
        """
        encoded = self.__encode(value)
        ts = timestamp if timestamp is not None else datetime.now().astimezone()
        await self.__storage.series_record(
            self.__app_name,
            self.__scope,
            series,
            encoded,
            ts,
        )

    async def series(
        self,
        series: str,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
    ) -> Sequence[SeriesPoint]:
        """Return recorded points for ``series`` in timestamp order (ascending).

        ``since``/``until`` bound the time range (inclusive); ``limit`` caps the
        number of returned points (the earliest matching ones).
        """
        rows = await self.__storage.series_query(
            self.__app_name,
            self.__scope,
            series,
            since=since,
            until=until,
            limit=limit,
        )
        return [SeriesPoint(timestamp=datetime.fromisoformat(ts), value=self.__decode(value)) for ts, value in rows]


class SeriesPoint:
    """A single recorded time-series point returned by :meth:`StoragePlugin.series`."""

    __slots__ = ("timestamp", "value")

    def __init__(self, *, timestamp: datetime, value: Any) -> None:  # noqa: ANN401
        self.timestamp = timestamp
        self.value = value

    def __repr__(self) -> str:
        return f"SeriesPoint(timestamp={self.timestamp!r}, value={self.value!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SeriesPoint):
            return NotImplemented
        return self.timestamp == other.timestamp and self.value == other.value

    def __hash__(self) -> int:
        return hash((self.timestamp, self.value))


__all__ = [
    "SeriesPoint",
    "StorageError",
    "StoragePlugin",
    "StorageSerializationError",
]
