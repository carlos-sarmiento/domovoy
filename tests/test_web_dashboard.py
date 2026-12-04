# ruff: noqa: S101
from __future__ import annotations

import asyncio
import datetime
import logging
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import encode_basic_auth, web
from aiohttp.test_utils import TestClient, TestServer

from domovoy.applications import AppConfigBase
from domovoy.applications.dashboard import (
    AppDashboard,
    DashboardArtifact,
    DashboardConfig,
    DashboardHistoryChart,
    DashboardHistorySeries,
    WeeklySetpoint,
)
from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.engine.engine import AppEngine
from domovoy.core.services.webapi.dashboard import WebDashboard
from domovoy.core.services.webapi.dashboard_settings import DashboardSettings, discover_settings
from domovoy.plugins.hass.core import EntityState
from domovoy.plugins.hass.entity_id import EntityID


@dataclass(frozen=True)
class ExampleConfig(AppConfigBase):
    thermostat: str = field(
        default="climate.room",
        metadata={"dashboard": DashboardConfig(label="Thermostat", domains=("climate",))},
    )
    interval: int = field(
        default=5,
        metadata={"dashboard": DashboardConfig(label="Interval", minimum=1, editable=False)},
    )
    valves: tuple[SimpleNamespace, ...] = field(default_factory=lambda: (
        SimpleNamespace(entity="climate.room"), SimpleNamespace(entity="climate.bedroom"),
    ))
    schedule: list[WeeklySetpoint] = field(
        default_factory=list,
        metadata={"dashboard": DashboardConfig(
            label="Setpoints", weekly_setpoints=True, setpoint_entities_from=("valves", "entity"),
        )},
    )
    internal: str = "not part of the dashboard"


SPEC = AppDashboard(title="Example", show_logs=True)


def state(entity_id: str, value: str) -> EntityState:
    now = datetime.datetime.now(datetime.UTC)
    return EntityState(EntityID(entity_id), value, now, now, {}, {})


class WebDashboardTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        logger = logging.getLogger("test-dashboard")
        logger.setLevel(logging.INFO)
        self.wrapper = cast(
            "AppWrapper",
            SimpleNamespace(
                config=ExampleConfig(),
                app_name="example",
                status=AppStatus.RUNNING,
                logger=logger,
                app=SimpleNamespace(
                    dashboard=SPEC,
                    get_dashboard_history=lambda entity: self.history_transform(entity),
                    get_dashboard_artifacts=lambda: (
                        DashboardArtifact(entity_id="sensor.room", label="Room temperature"),
                    ),
                    hass=SimpleNamespace(
                        send_raw_command=AsyncMock(),
                        get_all_entities=lambda: [
                            state("climate.room", "heat"),
                            state("climate.bedroom", "idle"),
                            state("sensor.room", "20.5"),
                        ],
                    ),
                ),
            ),
        )
        self.history_transform = Mock(return_value=None)
        self.save = AsyncMock()
        self.dashboard = WebDashboard("test-token", AsyncMock(return_value={"example": self.wrapper}), self.save)
        self.dashboard.watch(self.wrapper)
        logger.info("in-scope log", extra={"app_id": str(id(self.wrapper))})
        logger.warning("unrelated app log", extra={"app_id": "another"})
        server = web.Application(middlewares=[self.dashboard.authenticate])
        server.add_routes(self.dashboard.routes())
        self.client = await self.enterAsyncContext(TestClient(TestServer(server)))
        self.auth = {"Authorization": encode_basic_auth("domovoy", "test-token")}

    async def asyncTearDown(self) -> None:
        self.dashboard.forget(self.wrapper)

    async def test_requires_auth_and_exposes_only_declared_information(self) -> None:
        response = await self.client.get("/dashboard/")
        assert response.status == 401
        response = await self.client.get("/dashboard/assets/dashboard.js")
        assert response.status == 401

        response = await self.client.get("/dashboard/api/apps/example", headers=self.auth)
        assert response.status == 200
        data = await response.json()
        assert {field["name"] for field in data["fields"]} == {"thermostat", "interval", "schedule"}
        assert {choice["id"] for choice in data["choices"]} == {"climate.room", "climate.bedroom"}
        assert data["artifacts"] == ["sensor.room"]
        assert {row["id"] for row in data["updates"]} == {"climate.room", "sensor.room"}
        assert len(data["logs"]) == 1
        assert "in-scope log" in data["logs"][0]

    async def test_weekly_setpoints_save_from_an_empty_schedule(self) -> None:
        url = "/dashboard/api/apps/example"
        response = await self.client.get(url, headers=self.auth)
        data = await response.json()
        field = next(field for field in data["fields"] if field["name"] == "schedule")
        assert field["kind"] == "weekly_setpoints"
        assert field["value"] == []
        assert field["setpoint_entities"] == ["climate.room", "climate.bedroom"]
        headers = self.auth | {"X-Domovoy-CSRF": data["csrf"], "If-Match": data["revision"]}
        setpoint = {"weekday": 0, "time": "07:00", "targets": {"climate.room": 19.5, "climate.bedroom": 18}}
        response = await self.client.put(url, headers=headers, json={"schedule": [setpoint, setpoint]})
        assert response.status == 400
        response = await self.client.put(
            url, headers=headers, json={"schedule": [setpoint | {"targets": {"climate.other": 20}}]},
        )
        assert response.status == 400
        self.save.assert_not_awaited()
        response = await self.client.put(url, headers=headers, json={"schedule": [setpoint]})
        assert response.status == 200
        self.save.assert_awaited_once_with(self.wrapper, {"schedule": [setpoint]})

    async def test_history_only_queries_configured_entities_and_artifacts(self) -> None:
        url = "/dashboard/api/apps/example/history"
        command = cast("AsyncMock", self.wrapper.app.hass.send_raw_command)
        command.return_value = {"sensor.room": [{"lu": 123, "s": "20.5"}, {"lc": 456, "s": "unavailable"}]}
        response = await self.client.get(url, params={"entity": "climate.bedroom"}, headers=self.auth)
        assert response.status == 404
        response = await self.client.get(url, params={"entity": "sensor.room", "hours": "200"}, headers=self.auth)
        assert response.status == 400
        command.assert_not_awaited()
        response = await self.client.get(url, params={"entity": "sensor.room", "hours": "6"}, headers=self.auth)
        assert response.status == 200
        data = await response.json()
        assert data["end"] - data["start"] == 21600
        assert data["points"] == [[123, "20.5"], [456, "unavailable"]]
        assert command.await_args
        assert command.await_args.args[0] == "history/history_during_period"
        assert command.await_args.args[1]["entity_ids"] == ["sensor.room"]

    async def test_history_function_receives_recorded_attributes_and_update_timestamp(self) -> None:
        command = cast("AsyncMock", self.wrapper.app.hass.send_raw_command)
        command.return_value = {"climate.room": [{"lu": 456, "lc": 123, "s": "heat", "a": {"temperature": 21}}]}
        transform = Mock(return_value=DashboardHistoryChart(
            series=[DashboardHistorySeries(label="Target", points=[(456, 21)])],
        ))
        self.history_transform.return_value = transform
        response = await self.client.get(
            "/dashboard/api/apps/example/history", params={"entity": "climate.room"}, headers=self.auth,
        )
        assert response.status == 200
        data = await response.json()
        sample, = transform.call_args.args[0]
        assert sample.timestamp == 456
        assert sample.attributes == {"temperature": 21}
        assert data["chart"]["series"] == [{"label": "Target", "points": [[456, 21]]}]
        assert command.await_args
        args = command.await_args.args[1]
        assert args["minimal_response"] is False
        assert args["no_attributes"] is False
        assert args["significant_changes_only"] is False

    async def test_validates_csrf_editability_and_entity_domain_before_save(self) -> None:
        url = "/dashboard/api/apps/example"
        response = await self.client.get(url, headers=self.auth)
        csrf = (await response.json())["csrf"]
        response = await self.client.put(url, headers=self.auth, json={"thermostat": "climate.bedroom"})
        assert response.status == 403
        headers = {"X-Domovoy-CSRF": csrf, "If-Match": WebDashboard.revision(self.wrapper)}
        stale = await self.client.put(
            url,
            headers=self.auth | headers | {"If-Match": "old"},
            json={"thermostat": "climate.bedroom"},
        )
        assert stale.status == 409
        for change in ({"thermostat": "sensor.room"}, {"thermostat": "climate.unknown"}, {"interval": 10}):
            response = await self.client.put(url, headers=self.auth | headers, json=change)
            assert response.status == 400
        self.save.assert_not_called()

        response = await self.client.put(url, headers=self.auth | headers, json={"thermostat": "climate.bedroom"})
        assert response.status == 200
        self.save.assert_awaited_once_with(self.wrapper, {"thermostat": "climate.bedroom"})

    async def test_settings_reload_keeps_code_defaults_and_only_applies_editable_fields(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "web-ui.json"
            DashboardSettings(path).save(
                "example",
                {"thermostat": "climate.bedroom", "interval": 50, "internal": "bad"},
            )
            original = ExampleConfig()
            result = DashboardSettings(path).apply("example", original)
            assert result == ExampleConfig(thermostat="climate.bedroom")
            assert original.thermostat == "climate.room"

    async def test_failed_app_reload_restores_previous_settings(self) -> None:
        with TemporaryDirectory() as directory:
            settings = DashboardSettings(Path(directory) / "web-ui.json")
            settings.save("example", {"thermostat": "climate.room"})
            engine = object.__new__(AppEngine)
            registration = SimpleNamespace(app_name="example", config=ExampleConfig(), active_instance=self.wrapper)

            async def failed_reload(_registration: object) -> None:
                assert DashboardSettings(settings.path).overrides["example"]["thermostat"] == "climate.room"
                assert settings.staged["example"]["thermostat"] == "climate.bedroom"
                registration.active_instance = None

            restart = AsyncMock()
            with (
                patch.object(engine, "_AppEngine__dashboard_lock", asyncio.Lock(), create=True),
                patch.object(engine, "_AppEngine__dashboard_settings", settings, create=True),
                patch.object(engine, "_AppEngine__app_registrations", {"example": registration}, create=True),
                patch.object(engine, "_AppEngine__reload_app", failed_reload),
                patch.object(engine, "_AppEngine__start_app", restart),
                self.assertRaisesRegex(ValueError, "Previous settings were restored"),  # noqa: PT027
            ):
                await engine._AppEngine__save_dashboard_settings(  # type: ignore[attr-defined]  # noqa: SLF001
                    self.wrapper,
                    {"thermostat": "climate.bedroom"},
                )

            assert settings.overrides["example"] == {"thermostat": "climate.room"}
            restart.assert_awaited_once_with(registration)

    async def test_damaged_storage_and_stale_overrides_keep_defaults(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "web-ui.json"
            path.write_text("{bad", encoding="utf-8")
            with self.assertLogs("domovoy.core.services.webapi.dashboard_settings", "WARNING"):
                settings = DashboardSettings(path)
            assert settings.apply("example", ExampleConfig()) == ExampleConfig()
            settings.save("example", {"thermostat": "sensor.old"})
            with self.assertLogs("domovoy.core.services.webapi.dashboard_settings", "WARNING"):
                assert settings.apply("example", ExampleConfig()) == ExampleConfig()

    async def test_passwordless_mode_accepts_ips_and_still_checks_writes(self) -> None:
        dashboard = WebDashboard(None, AsyncMock(return_value={"example": self.wrapper}), self.save)
        app = web.Application(middlewares=[dashboard.authenticate])
        app.add_routes(dashboard.routes())
        async with TestClient(TestServer(app)) as client:
            url = "/dashboard/api/apps/example"
            response = await client.get(url)
            assert response.status == 200
            data = await response.json()
            response = await client.get(url, headers={"Host": "untrusted.example"})
            assert response.status == 403
            change = {"thermostat": "climate.bedroom"}
            response = await client.put(url, json=change)
            assert response.status == 403
            response = await client.put(
                url,
                headers={"X-Domovoy-CSRF": data["csrf"], "If-Match": data["revision"]},
                json=change,
            )
            assert response.status == 200

    async def test_configuration_roots_create_independent_sections(self) -> None:
        @dataclass
        class Nested:
            limit: int = field(default=12, metadata={"dashboard": DashboardConfig(label="Limit")})

        @dataclass
        class Config:
            title: str = field(default="Test", metadata={"dashboard": DashboardConfig()})
            boiler: Nested = field(default_factory=Nested)
            trvs: list[Nested] = field(
                default_factory=lambda: [Nested(), Nested()],
                metadata={"dashboard": DashboardConfig(label="TRV")},
            )

        settings = list(discover_settings(Config()))
        assert [setting.name for setting in settings] == ["title", "boiler.limit", "trvs.0.limit", "trvs.1.limit"]
        assert [setting.group.label if setting.group else None for setting in settings] == [
            None,
            "Boiler",
            "TRV 1",
            "TRV 2",
        ]
        assert [setting.label for setting in settings[1:]] == ["Limit", "Limit", "Limit"]
