# ruff: noqa: S101
from __future__ import annotations

import datetime
import logging
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, cast
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import encode_basic_auth
from aiohttp.test_utils import TestClient, TestServer

from domovoy.applications import AppBase, AppConfigBase
from domovoy.core.app_infra import AppStatus
from domovoy.mixins.dashboard import (
    AppDashboard,
    DashboardArtifact,
    DashboardConfig,
    DashboardHistoryChart,
    DashboardHistorySeries,
    DashboardMixin,
    DashboardServer,
    DashboardServerConfig,
    WeeklySetpoint,
    set_dashboard_server,
    setpoint_rule,
)
from domovoy.mixins.dashboard.settings import DashboardSettings, discover_settings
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
    valves: tuple[SimpleNamespace, ...] = field(
        default_factory=lambda: (
            SimpleNamespace(entity="climate.room"),
            SimpleNamespace(entity="climate.bedroom"),
        ),
    )
    schedule: list[WeeklySetpoint] = field(
        default_factory=list,
        metadata={
            "dashboard": DashboardConfig(
                label="Setpoints",
                weekly_setpoints=True,
                setpoint_entities_from=("valves", "entity"),
            ),
        },
    )
    internal: str = "not part of the dashboard"


SPEC = AppDashboard(title="Example", show_logs=True)


def state(entity_id: str, value: str) -> EntityState:
    now = datetime.datetime.now(datetime.UTC)
    return EntityState(EntityID(entity_id), value, now, now, {}, {})


def fake_app(
    name: str = "example",
    status: AppStatus = AppStatus.RUNNING,
    logger: logging.Logger | None = None,
    **overrides: object,
) -> DashboardMixin.DashboardMixinImpl:
    """Build a stand-in for the per-instance object the dashboard server reads."""
    app = SimpleNamespace(
        app_name=name,
        title=SPEC.title,
        options=SPEC,
        config=ExampleConfig(),
        defaults=ExampleConfig(),
        meta=Mock(get_app_name=Mock(return_value=name), get_status=Mock(return_value=status), restart_app=AsyncMock()),
        get_history=lambda _entity: None,
        get_artifacts=lambda: (DashboardArtifact(entity_id="sensor.room", label="Room temperature"),),
        get_log_source=lambda: (logger or logging.getLogger("test-dashboard"), f"{name}-{id(app)}"),
        hass=SimpleNamespace(
            send_raw_command=AsyncMock(),
            get_all_entities=lambda: [
                state("climate.room", "heat"),
                state("climate.bedroom", "idle"),
                state("sensor.room", "20.5"),
            ],
        ),
    )
    for key, value in overrides.items():
        setattr(app, key, value)
    return cast("DashboardMixin.DashboardMixinImpl", app)


class DashboardServerTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.directory = self.enterContext(TemporaryDirectory())
        self.logger = logging.getLogger("test-dashboard")
        self.logger.setLevel(logging.INFO)
        self.history_transform = Mock(return_value=None)
        self.app = fake_app(get_history=self.history_transform, get_log_source=lambda: (self.logger, "app-1"))
        self.server = self.make_server("test-token")
        self.server.register(self.app)
        self.save = self.enterContext(patch.object(self.server, "apply_settings", AsyncMock()))
        self.logger.info("in-scope log", extra={"app_id": "app-1"})
        self.logger.warning("unrelated app log", extra={"app_id": "another"})
        self.client = await self.enterAsyncContext(TestClient(TestServer(self.server.application())))
        self.auth = {"Authorization": encode_basic_auth("domovoy", "test-token")}

    async def asyncTearDown(self) -> None:
        self.server.unregister(self.app)

    def make_server(self, token: str | None) -> DashboardServer:
        return DashboardServer(
            DashboardServerConfig(
                token=token,
                require_auth=token is not None,
                settings_file=Path(self.directory) / "dashboard.json",
            ),
        )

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

    async def test_lists_only_live_apps(self) -> None:
        self.server.register(fake_app("broken", AppStatus.FAILED))
        response = await self.client.get("/dashboard/api/apps", headers=self.auth)
        assert await response.json() == [{"name": "example", "title": "Example", "status": "running"}]
        response = await self.client.get("/dashboard/api/apps/broken", headers=self.auth)
        assert response.status == 404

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
            url,
            headers=headers,
            json={"schedule": [setpoint | {"targets": {"climate.other": 20}}]},
        )
        assert response.status == 400
        for cron in ("0 9 32 * *", "0 7 1 * 1", "0 25 * * *", "0 7 * * 7", "", "0 7 * * 1"):
            invalid = {"cron": cron, "temperature": 19}
            response = await self.client.put(url, headers=headers, json={"schedule": [setpoint, invalid]})
            assert response.status == 400
        self.save.assert_not_awaited()
        for name in (123, "a" * 101, "two\nlines"):
            response = await self.client.put(url, headers=headers, json={"schedule": [setpoint | {"name": name}]})
            assert response.status == 400
        for enabled in (0, "false", None):
            response = await self.client.put(url, headers=headers, json={"schedule": [setpoint | {"enabled": enabled}]})
            assert response.status == 400
        rows = [
            setpoint,
            *(
                {"name": f"Routine {cron}", "cron": cron, "targets": {"climate.room": 19}}
                for cron in ("0 7 * * *", "30 8 * * 0,6", "15 9 31 * *")
            ),
        ]
        rows[1]["enabled"] = False
        rows[2]["enabled"] = True
        response = await self.client.put(url, headers=headers, json={"schedule": rows})
        assert response.status == 200
        self.save.assert_awaited_once_with(self.app, {"schedule": rows})

    async def test_shared_fields_persist_and_validate(self) -> None:
        @dataclass(frozen=True)
        class Routine(AppConfigBase):
            name: str = field(default="Morning", metadata={"dashboard": DashboardConfig()})
            enabled: bool = field(default=True, metadata={"dashboard": DashboardConfig()})
            when: str = field(default="0 7 * * *", metadata={"dashboard": DashboardConfig(cron=True)})

        defaults = Routine()
        assert [item.kind for item in discover_settings(defaults)] == ["text", "boolean", "cron"]
        with TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            DashboardSettings(path).save("example", {"when": "30 8 * * 0,6", "enabled": False, "name": "Weekend"})
            settings = DashboardSettings(path)
            assert settings.apply("example", defaults) == Routine(name="Weekend", enabled=False, when="30 8 * * 0,6")
            settings.staged["example"] = {"when": "0 30 * * *"}
            with self.assertRaises(ValueError):  # noqa: PT027
                settings.apply("example", defaults)
        assert setpoint_rule({"cron": "30 8 * * 0,6"}) == ("08:30", None, (5, 6))
        assert setpoint_rule({"weekday": 6, "time": "08:30"}) == ("08:30", None, (6,))
        assert setpoint_rule({"cron": "0 7 31 * *"}) == ("07:00", 31, ())

    async def test_history_only_queries_configured_entities_and_artifacts(self) -> None:
        url = "/dashboard/api/apps/example/history"
        command = cast("AsyncMock", self.app.hass.send_raw_command)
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
        command = cast("AsyncMock", self.app.hass.send_raw_command)
        command.return_value = {"climate.room": [{"lu": 456, "lc": 123, "s": "heat", "a": {"temperature": 21}}]}
        transform = Mock(
            return_value=DashboardHistoryChart(series=[DashboardHistorySeries(label="Target", points=[(456, 21)])]),
        )
        self.history_transform.return_value = transform
        response = await self.client.get(
            "/dashboard/api/apps/example/history",
            params={"entity": "climate.room"},
            headers=self.auth,
        )
        assert response.status == 200
        data = await response.json()
        (sample,) = transform.call_args.args[0]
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
        headers = {"X-Domovoy-CSRF": csrf, "If-Match": DashboardServer.revision(self.app)}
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
        self.save.assert_awaited_once_with(self.app, {"thermostat": "climate.bedroom"})

    async def test_passwordless_mode_accepts_ips_and_still_checks_writes(self) -> None:
        server = self.make_server(None)
        server.register(self.app)
        self.enterContext(patch.object(server, "apply_settings", AsyncMock()))
        async with TestClient(TestServer(server.application())) as client:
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
        server.unregister(self.app)


class ApplySettingsTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.directory = self.enterContext(TemporaryDirectory())
        self.server = DashboardServer(DashboardServerConfig(settings_file=Path(self.directory) / "dashboard.json"))
        self.server.settings.save("example", {"thermostat": "climate.room"})
        self.app = fake_app()
        self.server.register(self.app)
        self.restart = cast("AsyncMock", self.app.meta.restart_app)

    async def test_successful_restart_persists_settings(self) -> None:
        async def restart() -> None:
            assert self.server.settings.staged["example"] == {"thermostat": "climate.bedroom"}
            self.server.unregister(self.app)
            self.server.register(fake_app())

        self.restart.side_effect = restart
        await self.server.apply_settings(self.app, {"thermostat": "climate.bedroom"})

        assert DashboardSettings(self.server.settings.path).overrides["example"] == {"thermostat": "climate.bedroom"}
        assert self.server.settings.staged == {}
        self.restart.assert_awaited_once()

    async def test_failed_restart_restores_previous_settings(self) -> None:
        calls: list[dict[str, Any]] = []

        async def restart() -> None:
            calls.append(dict(self.server.settings.staged))
            assert DashboardSettings(self.server.settings.path).overrides["example"]["thermostat"] == "climate.room"
            self.server.unregister(self.app)
            if len(calls) == 1:
                self.server.register(fake_app(status=AppStatus.FAILED))
            else:
                self.server.register(fake_app())

        self.restart.side_effect = restart
        with self.assertRaisesRegex(ValueError, "Previous settings were restored"):  # noqa: PT027
            await self.server.apply_settings(self.app, {"thermostat": "climate.bedroom"})

        assert calls == [{"example": {"thermostat": "climate.bedroom"}}, {}]
        assert self.server.settings.overrides["example"] == {"thermostat": "climate.room"}

    async def test_does_not_claim_recovery_when_both_restarts_fail(self) -> None:
        async def restart() -> None:
            self.server.register(fake_app(status=AppStatus.FAILED))

        self.restart.side_effect = restart
        with self.assertRaisesRegex(ValueError, "Rollback failed"):  # noqa: PT027
            await self.server.apply_settings(self.app, {"thermostat": "climate.bedroom"})
        assert self.restart.await_count == 2
        assert not self.server.settings.staged
        assert DashboardSettings(self.server.settings.path).overrides["example"] == {"thermostat": "climate.room"}

    async def test_rejects_saves_from_a_replaced_instance(self) -> None:
        self.server.register(fake_app())
        with self.assertRaisesRegex(ValueError, "The app reloaded"):  # noqa: PT027
            await self.server.apply_settings(self.app, {"thermostat": "climate.bedroom"})
        self.restart.assert_not_awaited()


class SettingsTests(IsolatedAsyncioTestCase):
    async def test_settings_reload_keeps_code_defaults_and_only_applies_editable_fields(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "dashboard.json"
            DashboardSettings(path).save(
                "example",
                {"thermostat": "climate.bedroom", "interval": 50, "internal": "bad"},
            )
            original = ExampleConfig()
            result = DashboardSettings(path).apply("example", original)
            assert result == ExampleConfig(thermostat="climate.bedroom")
            assert original.thermostat == "climate.room"

    async def test_damaged_storage_and_stale_overrides_keep_defaults(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "dashboard.json"
            path.write_text("{bad", encoding="utf-8")
            with self.assertLogs("domovoy.mixins.dashboard.settings", "WARNING"):
                settings = DashboardSettings(path)
            assert settings.apply("example", ExampleConfig()) == ExampleConfig()
            settings.save("example", {"thermostat": "sensor.old"})
            with self.assertLogs("domovoy.mixins.dashboard.settings", "WARNING"):
                assert settings.apply("example", ExampleConfig()) == ExampleConfig()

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


class ExampleApp(DashboardMixin, AppBase[ExampleConfig]):
    dashboard_options = SPEC


class MixinTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        self.server = DashboardServer(DashboardServerConfig(settings_file=Path(directory) / "dashboard.json"))
        self.server.settings.save("example", {"thermostat": "climate.bedroom"})
        self.enterContext(patch.object(self.server, "start", AsyncMock()))
        set_dashboard_server(self.server)
        self.addCleanup(set_dashboard_server, None)
        self.logger = logging.getLogger("test-dashboard-mixin")
        self.addCleanup(self.logger.handlers.clear)

    def build(self) -> ExampleApp:
        meta = Mock(get_app_name=Mock(return_value="example"), get_status=Mock(return_value=AppStatus.RUNNING))
        log = SimpleNamespace(_wrapper=SimpleNamespace(logger=self.logger), exception=Mock())
        plugins = [Mock() for _ in range(13)]
        return ExampleApp(ExampleConfig(), meta, log, *plugins)  # type: ignore[arg-type]

    async def test_applies_saved_overrides_on_initialize_and_keeps_registered_defaults(self) -> None:
        app = self.build()
        assert app.config.thermostat == "climate.room"
        await app.initialize()
        assert app.config.thermostat == "climate.bedroom"
        assert app.dashboard.config is app.config
        assert app.dashboard.defaults == ExampleConfig()
        assert app.dashboard.title == "Example"

    async def test_registers_once_and_unregisters_on_finalize(self) -> None:
        app = self.build()
        # Domovoy calls the parent's initialize() and then the app's, which here is the same method.
        await app.initialize()
        await app.initialize()
        assert self.server._live_apps() == {"example": app.dashboard}  # noqa: SLF001
        assert len(self.logger.handlers) == 1
        await app.finalize()
        assert self.server._live_apps() == {}  # noqa: SLF001
        assert self.logger.handlers == []

    async def test_a_new_instance_replaces_one_that_did_not_finalize(self) -> None:
        stale = self.build()
        await stale.initialize()
        fresh = self.build()
        await fresh.initialize()
        assert self.server._live_apps() == {"example": fresh.dashboard}  # noqa: SLF001
        assert len(self.logger.handlers) == 1
        await fresh.finalize()
        assert self.logger.handlers == []

    async def test_runs_without_a_dashboard_when_the_server_is_disabled(self) -> None:
        set_dashboard_server(None)
        with patch.dict("os.environ", {}, clear=True), self.assertLogs("domovoy.mixins.dashboard.web", "WARNING"):
            app = self.build()
            await app.initialize()
            await app.finalize()
        assert app.config == ExampleConfig()
