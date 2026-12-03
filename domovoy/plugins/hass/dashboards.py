"""Create Home Assistant dashboards declared by Domovoy apps."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .exceptions import HassApiCommandError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .types import HassData


@dataclass(frozen=True, kw_only=True)
class LovelaceDashboard:
    """Initial configuration of a user-editable Home Assistant dashboard."""

    url_path: str
    title: str
    config: dict[str, Any]
    icon: str = "mdi:view-dashboard"
    show_in_sidebar: bool = True
    require_admin: bool = False


@dataclass(frozen=True, kw_only=True)
class LovelaceCardUpdate:
    """Properties an app owns on a card already present in a dashboard."""

    dashboard_path: str
    card_type: str
    title: str
    properties: dict[str, Any]


class LovelaceDashboards:
    def __init__(self, send_command: Callable[[str, HassData], Awaitable[HassData | list[HassData]]]) -> None:
        self._send_command = send_command
        self._lock = asyncio.Lock()

    async def ensure(self, dashboard: LovelaceDashboard) -> None:
        """Create and seed a storage dashboard, preserving existing configurations."""
        async with self._lock:
            dashboards = await self._send_command("lovelace/dashboards/list", {})
            if not isinstance(dashboards, list):
                msg = "Home Assistant returned an unexpected dashboard list"
                raise TypeError(msg)

            path: HassData = {"url_path": dashboard.url_path}
            if not any(entry.get("url_path") == dashboard.url_path for entry in dashboards):
                await self._send_command(
                    "lovelace/dashboards/create",
                    {
                        **path,
                        "title": dashboard.title,
                        "icon": dashboard.icon,
                        "show_in_sidebar": dashboard.show_in_sidebar,
                        "require_admin": dashboard.require_admin,
                    },
                )

            try:
                await self._send_command("lovelace/config", path)
            except HassApiCommandError as error:
                if error.full_response.get("error", {}).get("code") != "config_not_found":
                    raise
                # A dashboard entry can exist before its first configuration has been saved.
                await self._send_command("lovelace/config/save", {**path, "config": dashboard.config})

    async def update_card(self, update: LovelaceCardUpdate) -> None:
        """Update declared properties, preserving the card and dashboard layout."""
        async with self._lock:
            path: HassData = {"url_path": update.dashboard_path}
            try:
                config = await self._send_command("lovelace/config", path)
            except HassApiCommandError as error:
                if error.full_response.get("error", {}).get("code") not in {"config_not_found", "not_found"}:
                    raise
                return

            if not isinstance(config, dict):
                msg = "Home Assistant returned an unexpected dashboard configuration"
                raise TypeError(msg)
            document: dict[str, Any] = config
            changed = False
            for view in document.get("views", []):
                for group in (view, *view.get("sections", [])):
                    for card in group.get("cards", []):
                        if (card.get("type"), card.get("title")) != (update.card_type, update.title):
                            continue
                        if any(card.get(key) != value for key, value in update.properties.items()):
                            card.update(update.properties)
                            changed = True
            if changed:
                await self._send_command("lovelace/config/save", {**path, "config": document})
