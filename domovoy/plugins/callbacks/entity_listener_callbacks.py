from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from domovoy.plugins.hass.types import EntityID, HassValue

EntityListenerCallbackEmpty = Callable[[], Awaitable[None] | None]


# Full Callback
class EntityListenerCallbackFull(Protocol):
    def __call__(
        self,
        *,
        entity_id: EntityID,
        attribute: str,
        old: HassValue,
        new: HassValue,
    ) -> Awaitable[None] | None: ...


# Single Parameter Callback
class EntityListenerCallbackWithEntityID(Protocol):
    def __call__(self, *, entity_id: EntityID) -> Awaitable[None] | None: ...


class EntityListenerCallbackWithAttribute(Protocol):
    def __call__(self, *, attribute: str) -> Awaitable[None] | None: ...


class EntityListenerCallbackWithOld(Protocol):
    def __call__(self, *, old: HassValue) -> Awaitable[None] | None: ...


class EntityListenerCallbackWithNew(Protocol):
    def __call__(self, *, new: HassValue) -> Awaitable[None] | None: ...


EntityListenerCallbackWithSingleParam = (
    EntityListenerCallbackWithEntityID
    | EntityListenerCallbackWithAttribute
    | EntityListenerCallbackWithOld
    | EntityListenerCallbackWithNew
)


# Two Parameters Callback
class EntityListenerCallbackWithEntityIDAndAttribute(Protocol):
    def __call__(self, *, entity_id: EntityID, attribute: str) -> Awaitable[None] | None: ...


class EntityListenerCallbackWithEntityIDAndOld(Protocol):
    def __call__(self, *, entity_id: EntityID, old: HassValue) -> Awaitable[None] | None: ...


class EntityListenerCallbackWithEntityIDAndNew(Protocol):
    def __call__(self, *, entity_id: EntityID, new: HassValue) -> Awaitable[None] | None: ...


class EntityListenerCallbackWithAttributeAndOld(Protocol):
    def __call__(self, *, attribute: str, old: HassValue) -> Awaitable[None] | None: ...


class EntityListenerCallbackWithAttributeAndNew(Protocol):
    def __call__(self, *, attribute: str, new: HassValue) -> Awaitable[None] | None: ...


class EntityListenerCallbackWithOldAndNew(Protocol):
    def __call__(self, *, old: HassValue, new: HassValue) -> Awaitable[None] | None: ...


EntityListenerCallbackWithTwoParams = (
    EntityListenerCallbackWithEntityIDAndAttribute
    | EntityListenerCallbackWithEntityIDAndOld
    | EntityListenerCallbackWithEntityIDAndNew
    | EntityListenerCallbackWithAttributeAndOld
    | EntityListenerCallbackWithAttributeAndNew
    | EntityListenerCallbackWithOldAndNew
)


class EntityListenerCallbackWithAttributeAndOldAndNew(Protocol):
    def __call__(self, *, attribute: str, old: HassValue, new: HassValue) -> Awaitable[None] | None: ...


class EntityListenerCallbackWithEntityIDAndOldAndNew(Protocol):
    def __call__(self, *, entity_id: EntityID, old: HassValue, new: HassValue) -> Awaitable[None] | None: ...


class EntityListenerCallbackWithEntityIDAndAttributeAndNew(Protocol):
    def __call__(self, *, entity_id: EntityID, attribute: str, new: HassValue) -> Awaitable[None] | None: ...


class EntityListenerCallbackWithEntityIDAndAttributeAndOld(Protocol):
    def __call__(self, *, entity_id: EntityID, attribute: str, old: HassValue) -> Awaitable[None] | None: ...


EntityListenerCallbackWithThreeParams = (
    EntityListenerCallbackWithAttributeAndOldAndNew
    | EntityListenerCallbackWithEntityIDAndOldAndNew
    | EntityListenerCallbackWithEntityIDAndAttributeAndNew
    | EntityListenerCallbackWithEntityIDAndAttributeAndOld
)

EntityListenerCallback = (
    EntityListenerCallbackFull
    | EntityListenerCallbackWithThreeParams
    | EntityListenerCallbackWithTwoParams
    | EntityListenerCallbackWithSingleParam
    | EntityListenerCallbackEmpty
)
