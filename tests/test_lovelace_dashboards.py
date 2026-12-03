# ruff: noqa: S101
from __future__ import annotations

import asyncio
from unittest import IsolatedAsyncioTestCase

from domovoy.plugins.hass.dashboards import LovelaceDashboard, LovelaceDashboards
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
            return config
        if command == "lovelace/config/save":
            assert args["config"] == self.spec.config
            self.dashboards[self.path] = self.spec.config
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
