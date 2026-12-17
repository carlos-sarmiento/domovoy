"""State-transition filters for entity listeners.

This module isolates the *pure* part of listener filtering — deciding whether a
``(old, new)`` transition matches the author's ``to=`` / ``from_=`` constraints —
from the *stateful* part (``for_=`` stable-state timers), which lives in the
listener wrapper because it needs the plugin's clock/scheduler seam.

Design shared with rate controls (debounce/throttle/cooldown):

The wrapper evaluates transitions as an ordered pipeline of stages. This module
provides the first stage (``ListenerFilter``). The rate-control stage
(``_rate_gate`` in the listener wrapper) runs *after* the filter stage passes,
without touching this code: a transition that is rejected here never reaches the
rate-control stage, and a transition that passes here (or clears its ``for_``
timer) is handed to the next stage. The ``FilterDecision`` enum is the seam
between stages — a stage returns a decision and the wrapper acts on it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any

# A single filter value or a collection of them. ``to`` / ``from_`` accept either
# a scalar (``"on"``) or a tuple/list (``("off", "closed")``). Compared against
# the exact value delivered to the callback (raw state string for ``state``, or
# the attribute value / full-state dict for other attributes).
FilterValue = Any
FilterSpec = FilterValue | Sequence[FilterValue] | None


class FilterDecision(Enum):
    """Outcome of evaluating one pipeline stage against a transition.

    - ``PASS``: the transition satisfies this stage; hand it to the next stage
      (or invoke the callback if this is the last stage).
    - ``SKIP``: the transition is rejected by this stage; do not invoke the
      callback and record a ``SKIPPED_FILTERED`` history entry.
    - ``DEFER``: the transition matched but must be held (e.g. ``for_`` armed a
      stable-state timer); the callback will run later if the condition holds.
    """

    PASS = auto()
    SKIP = auto()
    DEFER = auto()


def _normalize(spec: FilterSpec) -> tuple[FilterValue, ...] | None:
    """Normalize a scalar-or-sequence filter spec into a tuple, or ``None``.

    ``None`` means "no constraint" (the field was not supplied). A scalar becomes
    a one-tuple; a tuple/list is preserved. ``str`` and ``bytes`` are treated as
    scalars even though they are technically sequences.
    """
    if spec is None:
        return None
    if isinstance(spec, (str, bytes)):
        return (spec,)
    if isinstance(spec, (tuple, list)):
        return tuple(spec)
    return (spec,)


@dataclass(frozen=True)
class ListenerFilter:
    """Immutable ``to=`` / ``from_=`` matcher over a state/attribute transition.

    Values compare with ``==`` against the same value delivered to the callback,
    so a numeric sensor state ``"23.5"`` is matched as the string ``"23.5"`` (the
    listener delivers the raw state value), a boolean-ish attribute matches the
    Python ``bool`` the callback receives, and so on — filter values must be
    written in the same shape the callback observes.

    Construct via :meth:`build` so scalar/sequence normalization happens once.
    """

    to: tuple[FilterValue, ...] | None
    from_: tuple[FilterValue, ...] | None

    @classmethod
    def build(cls, *, to: FilterSpec = None, from_: FilterSpec = None) -> ListenerFilter | None:
        """Build a filter, or ``None`` when neither constraint was supplied.

        Returning ``None`` for the no-constraint case lets the wrapper skip the
        entire filter stage cheaply and keeps existing (unfiltered) listeners on
        exactly their previous code path.
        """
        norm_to = _normalize(to)
        norm_from = _normalize(from_)
        if norm_to is None and norm_from is None:
            return None
        return cls(to=norm_to, from_=norm_from)

    @property
    def is_active(self) -> bool:
        """``True`` if this filter constrains anything (``to`` or ``from_``)."""
        return self.to is not None or self.from_ is not None

    def matches(self, old: object, new: object) -> bool:
        """Return ``True`` if the ``old -> new`` transition passes the filter.

        A ``None`` constraint matches anything. Both constraints must be
        satisfied (logical AND), mirroring Home Assistant's ``to:``/``from:``.
        """
        if self.to is not None and new not in self.to:
            return False
        if self.from_ is not None and old not in self.from_:  # noqa: SIM103
            return False
        return True

    def describe(self) -> str:
        """Short human string for GraphQL/MCP callback descriptions."""
        parts: list[str] = []
        if self.to is not None:
            parts.append(f"to={_fmt(self.to)}")
        if self.from_ is not None:
            parts.append(f"from_={_fmt(self.from_)}")
        return ", ".join(parts)


def _fmt(values: tuple[FilterValue, ...]) -> str:
    if len(values) == 1:
        return repr(values[0])
    return "(" + ", ".join(repr(v) for v in values) + ")"
