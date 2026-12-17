"""EntityGroup -- aggregate reads and edge-triggered listeners.

An ``EntityGroup`` wraps a list of EntityIDs and provides aggregate reads
(``all``/``any``/``count_where``/``states``/``min``/``max``/``mean``)
backed by the live HassCore state cache, plus a ``listen_group``
registration hook used by
:class:`~domovoy.plugins.callbacks.CallbacksPlugin`.
"""

from __future__ import annotations

import builtins
from collections.abc import Callable
from typing import TYPE_CHECKING

from domovoy.core.utils import as_float

if TYPE_CHECKING:
    from domovoy.plugins.hass.core import HassCore
    from domovoy.plugins.hass.types import EntityID, PrimitiveHassValue


class EntityGroup:
    """An ordered, immutable group of Home Assistant entity IDs.

    Instances are created via :meth:`~domovoy.plugins.hass.HassPlugin.group`.
    Reads are backed by the live state cache; there is no snapshot — every call
    to ``all``/``any``/etc. reads the current cache state.

    Args:
        entity_ids: The member entities (duplicate-free, order preserved).
        hass_core: The live ``HassCore`` the group reads from.

    """

    def __init__(
        self,
        entity_ids: list[EntityID],
        hass_core: HassCore,
    ) -> None:
        # Preserve order but deduplicate (keep first occurrence).
        seen: set[EntityID] = set()
        deduped: list[EntityID] = []
        for eid in entity_ids:
            if eid not in seen:
                seen.add(eid)
                deduped.append(eid)
        self._entity_ids: list[EntityID] = deduped
        self._hass_core = hass_core

    # ------------------------------------------------------------------
    # Core helpers
    # ------------------------------------------------------------------

    @property
    def entities(self) -> list[EntityID]:
        """The member entity IDs (ordered, duplicate-free)."""
        return list(self._entity_ids)

    def states(self) -> dict[EntityID, PrimitiveHassValue | None]:
        """Return a dict mapping each member entity to its current raw state.

        Entities absent from the cache (not yet loaded, removed) map to
        ``None``.
        """
        result: dict[EntityID, PrimitiveHassValue | None] = {}
        for eid in self._entity_ids:
            es = self._hass_core.get_state(eid)
            result[eid] = es.state if es is not None else None
        return result

    def _raw_state(self, entity_id: EntityID) -> PrimitiveHassValue | None:
        es = self._hass_core.get_state(entity_id)
        return es.state if es is not None else None

    # ------------------------------------------------------------------
    # Boolean / membership aggregates
    # ------------------------------------------------------------------

    def all(self, value: PrimitiveHassValue) -> bool:
        """Return ``True`` if **every** member's state equals *value*.

        An empty group returns ``True`` (vacuous truth, consistent with
        Python's ``all([])``.

        Args:
            value: The state value to compare against (string comparison).

        """
        return builtins.all(self._raw_state(eid) == value for eid in self._entity_ids)

    def any(self, value: PrimitiveHassValue) -> bool:
        """Return ``True`` if **at least one** member's state equals *value*.

        An empty group returns ``False``.

        Args:
            value: The state value to compare against.

        """
        return builtins.any(self._raw_state(eid) == value for eid in self._entity_ids)

    def count_where(self, value: PrimitiveHassValue) -> int:
        """Return the number of members whose state equals *value*.

        Args:
            value: The state value to count.

        """
        return sum(1 for eid in self._entity_ids if self._raw_state(eid) == value)

    def entities_in(self, value: PrimitiveHassValue) -> list[EntityID]:
        """Return the subset of members whose state equals *value*.

        Args:
            value: The state value to match.

        """
        return [eid for eid in self._entity_ids if self._raw_state(eid) == value]

    def where(self, predicate: Callable[[PrimitiveHassValue | None], bool]) -> list[EntityID]:
        """Return the subset of members for which *predicate* returns ``True``.

        Args:
            predicate: A callable taking the raw state and returning a bool.

        """
        return [eid for eid in self._entity_ids if predicate(self._raw_state(eid))]

    # ------------------------------------------------------------------
    # Numeric aggregates
    # ------------------------------------------------------------------

    def _numeric_states(self) -> list[float]:
        """Return the float-parsed states of all members that parse as numbers."""
        results: list[float] = []
        for eid in self._entity_ids:
            raw = self._raw_state(eid)
            if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
                # bools and non-scalar states (datetime, EntityID, None) are
                # never treated as numeric aggregation inputs.
                continue
            val = as_float(raw) if isinstance(raw, str) else float(raw)
            if val is not None:
                results.append(val)
        return results

    def min(self) -> float | None:
        """Return the minimum numeric state across all members.

        States that cannot be parsed as ``float`` are skipped.  Returns
        ``None`` when no member has a numeric state.
        """
        nums = self._numeric_states()
        return builtins.min(nums) if nums else None

    def max(self) -> float | None:
        """Return the maximum numeric state across all members.

        States that cannot be parsed as ``float`` are skipped.  Returns
        ``None`` when no member has a numeric state.
        """
        nums = self._numeric_states()
        return builtins.max(nums) if nums else None

    def mean(self) -> float | None:
        """Return the arithmetic mean of numeric states across all members.

        States that cannot be parsed as ``float`` are skipped.  Returns
        ``None`` when no member has a numeric state.
        """
        nums = self._numeric_states()
        return sum(nums) / len(nums) if nums else None

    def __repr__(self) -> str:
        ids_repr = ", ".join(str(eid) for eid in self._entity_ids)
        return f"EntityGroup([{ids_repr}])"
