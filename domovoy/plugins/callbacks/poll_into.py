"""Support types for ``CallbacksPlugin.poll_into``.

``poll_into`` braids together pieces that already exist separately —
``run_every`` scheduling, ``self.http.get_json`` typed fetching, and ServEnt
entity updates — into a single call that owns the schedule, the fetch, the
extraction, failure counting, and the availability flip on repeated errors.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


class PollTarget(Protocol):
    """Structural type for ``poll_into`` targets.

    Any ServEnt entity wrapper (sensor, binary sensor, number, text, ...)
    satisfies this protocol: it must support writing a state and marking
    itself unavailable. ``set_to`` restores availability automatically,
    which is what makes recovery-on-success free.
    """

    async def set_to(self, state: Any, attributes: dict[str, object] | None = None) -> None:  # noqa: ANN401
        """Write a state (restores availability)."""
        ...

    async def set_unavailable(self) -> None:
        """Mark the entity ``unavailable`` in Home Assistant."""
        ...


@dataclass(frozen=True)
class PollErrorPolicy:
    """Error policy for :meth:`CallbacksPlugin.poll_into`.

    Attributes
    ----------
        mark_unavailable_after: Number of *consecutive* poll failures after
            which the target entity is marked ``unavailable``. The mark is
            issued once per failure streak (no repeated HA calls while the
            streak continues) and clears automatically on the next successful
            poll, because ``set_to`` restores availability.
            Values below 1 are clamped to 1.

    """

    mark_unavailable_after: int = 3


DEFAULT_POLL_ERROR_POLICY = PollErrorPolicy()
