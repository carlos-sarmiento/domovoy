from __future__ import annotations

import datetime
from dataclasses import dataclass


@dataclass(frozen=True)
class TodoItem:
    """A single to-do item from a Home Assistant to-do list entity.

    Attributes:
        summary: The to-do item title.
        uid: Unique identifier for the item (required by HA's todo domain).
        status: Current status of the item. Common values: "needs_action", "completed".
        due: Optional due date (date-only, not a datetime).
        description: Optional longer description or notes.

    """

    summary: str
    uid: str
    status: str
    due: datetime.date | None = None
    description: str | None = None
