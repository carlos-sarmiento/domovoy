# ruff: noqa: S101
from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import cast
from unittest import IsolatedAsyncioTestCase

from domovoy.plugins.hass.dashboards import LovelaceCardUpdate, LovelaceDashboard, LovelaceDashboards
from domovoy.plugins.hass.exceptions import HassApiCommandError
from domovoy.plugins.hass.types import HassData


class LovelaceTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.path = "room-comfort"
        self.commands: list[str] = []
        self.dashboards: dict[str, HassData | None] = {}
        self.lookup_error: str | None = None
        self.publisher = LovelaceDashboards(self.send_command)
        self.spec = LovelaceDashboard(
            url_path=self.path,
            title="Room comfort",
            config={"views": [{"title": "Living room"}]},
        )

    async def send_command(self, command: str, args: HassData) -> HassData | list[HassData]:
        self.commands.append(command)
        await asyncio.sleep(0)
        if command == "lovelace/dashboards/list":
            return [{"url_path": path} for path in self.dashboards]
        if command == "lovelace/dashboards/create":
            assert self.path not in self.dashboards
            self.dashboards[self.path] = None
            return {"url_path": self.path}
        if command == "lovelace/config":
            config = self.dashboards[self.path]
            if self.lookup_error or config is None:
                code = self.lookup_error or "config_not_found"
                raise HassApiCommandError(
                    command_id=1,
                    code=-1,
                    message=code,
                    full_response={"error": {"code": code}},
                    original_command={"type": command, **args},
                )
            return deepcopy(config)
        if command == "lovelace/config/save":
            config = args["config"]
            assert isinstance(config, dict)
            self.dashboards[self.path] = cast("HassData", config)
            return {}
        msg = f"Unexpected command: {command}"
        raise AssertionError(msg)

    async def test_concurrent_initialization_creates_dashboard_once(self) -> None:
        await asyncio.gather(self.publisher.ensure(self.spec), self.publisher.ensure(self.spec))

        assert self.commands.count("lovelace/dashboards/create") == 1
        assert self.commands.count("lovelace/config/save") == 1

    async def test_existing_user_edits_are_preserved(self) -> None:
        edited: HassData = {"views": [{"title": "My room"}]}
        self.dashboards[self.path] = edited

        await self.publisher.ensure(self.spec)

        assert self.dashboards[self.path] == edited
        assert self.commands == ["lovelace/dashboards/list", "lovelace/config"]

    async def test_recovers_if_creation_stopped_before_saving_cards(self) -> None:
        self.dashboards[self.path] = None

        await self.publisher.ensure(self.spec)

        assert self.dashboards[self.path] == self.spec.config
        assert "lovelace/dashboards/create" not in self.commands

    async def test_does_not_treat_permission_errors_as_missing_configuration(self) -> None:
        self.dashboards[self.path] = {}
        self.lookup_error = "unauthorized"

        with self.assertRaises(HassApiCommandError):  # noqa: PT027
            await self.publisher.ensure(self.spec)

        assert "lovelace/config/save" not in self.commands

    async def test_managed_card_update_preserves_user_layout_and_other_properties(self) -> None:
        document = {
            "views": [
                {
                    "sections": [
                        {
                            "cards": [
                                {"type": "markdown", "title": "App report", "content": "old", "layout": "wide"},
                                {"type": "markdown", "title": "User card", "content": "keep"},
                            ],
                        },
                    ],
                },
            ],
        }
        self.dashboards[self.path] = document  # type: ignore[assignment]
        update = LovelaceCardUpdate(
            dashboard_path=self.path,
            card_type="markdown",
            title="App report",
            properties={"content": "new"},
        )
        await self.publisher.update_card(update)
        await self.publisher.update_card(update)

        current = self.dashboards[self.path]
        assert current is not None
        assert "new" in str(current)
        assert "wide" in str(current)
        assert "keep" in str(current)
        assert self.commands.count("lovelace/config/save") == 1
