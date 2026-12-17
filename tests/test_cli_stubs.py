"""Tests for ``domovoy stubs`` type-stub bootstrap command."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _make_fake_states() -> list[dict[str, Any]]:
    """Return a minimal HA state list for testing."""
    return [
        {"entity_id": "light.living_room", "state": "on", "attributes": {}},
        {"entity_id": "light.kitchen", "state": "off", "attributes": {}},
        {"entity_id": "switch.pool_pump", "state": "off", "attributes": {}},
        {
            "entity_id": "sensor.outdoor_temp",
            "state": "22.5",
            "attributes": {"device_class": "temperature", "state_class": "measurement"},
        },
        {
            "entity_id": "sensor.mode",
            "state": "eco",
            "attributes": {"device_class": "enum", "options": ["eco", "comfort", "away"]},
        },
        {
            "entity_id": "select.fan_speed",
            "state": "low",
            "attributes": {"options": ["low", "medium", "high"]},
        },
        # Digit-leading entity name (should be prefixed with _ in stub)
        {"entity_id": "sensor.3d_printer_temp", "state": "180", "attributes": {"state_class": "measurement"}},
    ]


def _make_fake_services() -> dict[str, Any]:
    """Return a minimal HA services dict for testing."""
    return {
        "light": {
            "turn_on": {
                "target": {"entity": [{"domain": ["light"]}]},
                "fields": {
                    "brightness": {
                        "selector": {"number": {"min": 0, "max": 255, "step": 1}},
                    },
                },
            },
            "turn_off": {
                "target": {"entity": [{"domain": ["light"]}]},
                "fields": {},
            },
        },
        "homeassistant": {
            "restart": {
                "fields": {},
            },
        },
    }


def _fake_config() -> MagicMock:
    """Create a fake MainConfig with UTC timezone."""
    import pytz  # noqa: PLC0415

    cfg = MagicMock()
    cfg.hass_url = "ws://ha.local:8123"
    cfg.hass_access_token = "test-token"
    cfg.get_timezone.return_value = pytz.UTC
    return cfg


# ---------------------------------------------------------------------------
# Tests for _process_entity_states
# ---------------------------------------------------------------------------


class TestProcessEntityStates:
    def test_basic_domain_extraction(self) -> None:
        from domovoy.cli_stubs import _process_entity_states  # noqa: PLC0415

        states = [
            {"entity_id": "light.living_room", "state": "on", "attributes": {}},
            {"entity_id": "light.kitchen", "state": "off", "attributes": {}},
            {"entity_id": "switch.pool_pump", "state": "off", "attributes": {}},
        ]
        domains, sensor_info, select_info = _process_entity_states(states)
        assert "light" in domains
        assert domains["light"] == {"living_room", "kitchen"}
        assert "switch" in domains
        assert domains["switch"] == {"pool_pump"}
        assert not sensor_info
        assert not select_info

    def test_sensor_with_device_class(self) -> None:
        from domovoy.cli_stubs import _process_entity_states  # noqa: PLC0415

        states = [
            {
                "entity_id": "sensor.temp",
                "state": "22.5",
                "attributes": {"device_class": "temperature", "state_class": "measurement"},
            },
        ]
        domains, sensor_info, select_info = _process_entity_states(states)
        assert "temp" in sensor_info
        device_class, options = sensor_info["temp"]
        assert device_class == "temperature"
        assert options is None

    def test_sensor_without_device_class_but_with_state_class(self) -> None:
        from domovoy.cli_stubs import _process_entity_states  # noqa: PLC0415

        states = [
            {
                "entity_id": "sensor.counter",
                "state": "42",
                "attributes": {"state_class": "total_increasing"},
            },
        ]
        domains, sensor_info, select_info = _process_entity_states(states)
        device_class, options = sensor_info["counter"]
        assert device_class == "domovoy_number"
        assert options is None

    def test_sensor_enum_with_options(self) -> None:
        from domovoy.cli_stubs import _process_entity_states  # noqa: PLC0415

        states = [
            {
                "entity_id": "sensor.mode",
                "state": "eco",
                "attributes": {"device_class": "enum", "options": ["eco", "comfort"]},
            },
        ]
        domains, sensor_info, select_info = _process_entity_states(states)
        device_class, options = sensor_info["mode"]
        assert device_class == "enum"
        assert options == ["eco", "comfort"]

    def test_select_entity(self) -> None:
        from domovoy.cli_stubs import _process_entity_states  # noqa: PLC0415

        states = [
            {
                "entity_id": "select.fan_speed",
                "state": "low",
                "attributes": {"options": ["low", "medium", "high"]},
            },
        ]
        domains, sensor_info, select_info = _process_entity_states(states)
        assert "fan_speed" in select_info
        assert select_info["fan_speed"] == ["low", "medium", "high"]

    def test_skips_invalid_entity_ids(self) -> None:
        from domovoy.cli_stubs import _process_entity_states  # noqa: PLC0415

        states = [
            {"entity_id": "not_valid", "state": "on", "attributes": {}},
            {"entity_id": "", "state": "on", "attributes": {}},
            {"entity_id": "light.good", "state": "on", "attributes": {}},
        ]
        domains, _, _ = _process_entity_states(states)
        assert list(domains.keys()) == ["light"]

    def test_all_fake_states(self) -> None:
        from domovoy.cli_stubs import _process_entity_states  # noqa: PLC0415

        domains, sensor_info, select_info = _process_entity_states(_make_fake_states())
        assert "light" in domains
        assert len(domains["light"]) == 2
        assert "switch" in domains
        assert "sensor" in domains
        # sensor.3d_printer_temp has no device_class or state_class
        assert "3d_printer_temp" in domains["sensor"]
        assert "fan_speed" in select_info


# ---------------------------------------------------------------------------
# Tests for _connect_and_fetch
# ---------------------------------------------------------------------------


class _FakeHassWsServer:
    """Minimal fake HA WebSocket server for stubs tests."""

    def __init__(
        self,
        *,
        reject_auth: bool = False,
        hang: bool = False,
        states: list[dict[str, Any]] | None = None,
        services: dict[str, Any] | None = None,
        ha_version: str = "2024.1.0",
    ) -> None:
        self.reject_auth = reject_auth
        self.hang = hang
        self._states = states if states is not None else _make_fake_states()
        self._services = services if services is not None else _make_fake_services()
        self.ha_version = ha_version
        self._server: Any = None
        self.port = 0
        self.host = "127.0.0.1"

    async def _handle(self, ws: Any, path: str = "/") -> None:
        if self.hang:
            await asyncio.sleep(60)
            return

        # Send auth_required
        await ws.send(json.dumps({"type": "auth_required", "ha_version": self.ha_version}))

        # Receive auth message
        raw = await ws.recv()
        msg = json.loads(raw)

        if msg.get("type") == "auth" and not self.reject_auth:
            await ws.send(json.dumps({"type": "auth_ok", "ha_version": self.ha_version}))
        else:
            await ws.send(json.dumps({"type": "auth_invalid", "message": "Invalid access token"}))
            return

        # Handle get_states
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
            msg = json.loads(raw)
            if msg.get("type") == "get_states":
                await ws.send(
                    json.dumps({"id": msg.get("id", 1), "type": "result", "success": True, "result": self._states})
                )
        except Exception:  # noqa: BLE001
            return

        # Handle get_services
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
            msg = json.loads(raw)
            if msg.get("type") == "get_services":
                await ws.send(
                    json.dumps({"id": msg.get("id", 2), "type": "result", "success": True, "result": self._services})
                )
        except Exception:  # noqa: BLE001
            return

    async def start(self) -> None:
        try:
            from websockets.asyncio.server import serve  # noqa: PLC0415
        except ImportError:
            from websockets.server import serve  # type: ignore[no-redef]  # noqa: PLC0415

        self._server = await serve(self._handle, self.host, 0)
        sockets = list(self._server.sockets or [])
        self.port = sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    @property
    def url(self) -> str:
        return f"ws://{self.host}:{self.port}"


class TestConnectAndFetch:
    def test_unreachable_ha(self) -> None:
        from domovoy.cli_stubs import _FetchError, _connect_and_fetch  # noqa: PLC0415

        async def _run() -> str:
            try:
                await _connect_and_fetch("ws://127.0.0.1:1", "token", connect_timeout=1.0)
            except _FetchError as exc:
                return str(exc)
            return ""

        error = asyncio.run(_run())
        assert error
        assert "Cannot reach" in error or "Timed out" in error

    def test_auth_rejected(self) -> None:
        async def _run() -> str:
            from domovoy.cli_stubs import _FetchError, _connect_and_fetch  # noqa: PLC0415

            srv = _FakeHassWsServer(reject_auth=True)
            await srv.start()
            try:
                try:
                    await _connect_and_fetch(srv.url, "bad-token", connect_timeout=5.0)
                except _FetchError as exc:
                    return str(exc)
                return ""
            finally:
                await srv.stop()

        error = asyncio.run(_run())
        assert error
        assert "rejected" in error.lower() or "token" in error.lower()

    def test_successful_fetch(self) -> None:
        async def _run() -> tuple[list[dict[str, Any]], dict[str, Any]]:
            from domovoy.cli_stubs import _connect_and_fetch  # noqa: PLC0415

            srv = _FakeHassWsServer()
            await srv.start()
            try:
                return await _connect_and_fetch(srv.url, "good-token", connect_timeout=5.0)
            finally:
                await srv.stop()

        states, services = asyncio.run(_run())
        assert states is not None
        assert services is not None
        assert len(states) == len(_make_fake_states())
        assert "light" in services
        assert "homeassistant" in services


# ---------------------------------------------------------------------------
# Tests for generate_stubs (integration via mocks)
# ---------------------------------------------------------------------------


class TestGenerateStubs:
    """Test the generate_stubs function with mocked HA connection and file I/O."""

    def _make_config_file(self, tmp_path: Path) -> Path:
        cfg = tmp_path / "config.yml"
        cfg.write_text(
            "app_path: ./apps\n"
            "app_suffix: _apps\n"
            "timezone: UTC\n"
            "hass_url: ws://ha.local:8123\n"
            "hass_access_token: test-token\n"
        )
        return cfg

    def test_no_config_path_returns_error(self, tmp_path: Path) -> None:
        from domovoy.cli_stubs import generate_stubs  # noqa: PLC0415

        result = asyncio.run(generate_stubs(None, str(tmp_path / "typings")))
        assert not result.ok
        assert result.error is not None
        assert "config" in result.error.lower()

    def test_missing_config_file(self, tmp_path: Path) -> None:
        from domovoy.cli_stubs import generate_stubs  # noqa: PLC0415

        result = asyncio.run(generate_stubs(str(tmp_path / "nonexistent.yml"), str(tmp_path / "typings")))
        assert not result.ok
        assert result.error is not None

    def test_ha_not_configured(self, tmp_path: Path) -> None:
        cfg = tmp_path / "config.yml"
        cfg.write_text("app_path: ./apps\napp_suffix: _apps\ntimezone: UTC\n")

        import domovoy.core.configuration as _cfg_module  # noqa: PLC0415

        fake_cfg = MagicMock()
        fake_cfg.hass_url = None
        fake_cfg.hass_access_token = None

        from domovoy.cli_stubs import generate_stubs  # noqa: PLC0415

        with (
            patch.object(_cfg_module, "load_main_config_from_yaml"),
            patch.object(_cfg_module, "get_main_config", return_value=fake_cfg),
        ):
            result = asyncio.run(generate_stubs(str(cfg), str(tmp_path / "typings")))

        assert not result.ok
        assert result.error is not None
        assert "not configured" in result.error.lower() or "home assistant" in result.error.lower()

    def test_ha_unreachable(self, tmp_path: Path) -> None:
        cfg = tmp_path / "config.yml"
        cfg.write_text("app_path: ./apps\napp_suffix: _apps\ntimezone: UTC\n")

        import domovoy.core.configuration as _cfg_module  # noqa: PLC0415

        fake_cfg = MagicMock()
        fake_cfg.hass_url = "ws://127.0.0.1:1"
        fake_cfg.hass_access_token = "token"

        from domovoy.cli_stubs import generate_stubs  # noqa: PLC0415

        with (
            patch.object(_cfg_module, "load_main_config_from_yaml"),
            patch.object(_cfg_module, "get_main_config", return_value=fake_cfg),
        ):
            result = asyncio.run(generate_stubs(str(cfg), str(tmp_path / "typings"), connect_timeout=1.0))

        assert not result.ok
        assert result.error is not None

    def test_successful_generation(self, tmp_path: Path) -> None:
        """End-to-end: mocked WS + mocked stub generators produce success result."""
        cfg = tmp_path / "config.yml"
        cfg.write_text("app_path: ./apps\napp_suffix: _apps\ntimezone: UTC\n")
        out_dir = tmp_path / "typings" / "domovoy_typing"

        import domovoy.core.configuration as _cfg_module  # noqa: PLC0415

        fake_cfg = _fake_config()

        fake_states = _make_fake_states()
        fake_services = _make_fake_services()

        from domovoy.cli_stubs import generate_stubs  # noqa: PLC0415

        with (
            patch.object(_cfg_module, "load_main_config_from_yaml"),
            patch.object(_cfg_module, "get_main_config", return_value=fake_cfg),
            patch("domovoy.cli_stubs._connect_and_fetch", new=AsyncMock(return_value=(fake_states, fake_services))),
            patch("domovoy.plugins.hass.typing.entities.generate_stub_file_for_synthetic_entities") as mock_gen_e,
            patch("domovoy.plugins.hass.typing.services.generate_stub_file_for_synthetic_services") as mock_gen_s,
            patch("domovoy.plugins.hass.typing.entities.get_main_config", return_value=fake_cfg),
            patch("domovoy.plugins.hass.typing.services.get_main_config", return_value=fake_cfg),
        ):
            result = asyncio.run(generate_stubs(str(cfg), str(out_dir)))

        assert result.ok, f"Expected ok but got error: {result.error}"
        assert result.entities_path is not None
        assert result.services_path is not None
        assert result.entity_count == len(fake_states)  # one entity per state
        assert result.domain_count == len({s["entity_id"].split(".")[0] for s in fake_states})
        assert result.service_count == 3  # turn_on + turn_off + restart
        assert result.service_domain_count == 2  # light + homeassistant
        mock_gen_e.assert_called_once()
        mock_gen_s.assert_called_once()

    def test_generation_writes_stub_files(self, tmp_path: Path) -> None:
        """With real stub generators (mocked config), files are actually written."""
        import pytz  # noqa: PLC0415

        cfg = tmp_path / "config.yml"
        cfg.write_text("app_path: ./apps\napp_suffix: _apps\ntimezone: UTC\n")
        out_dir = tmp_path / "typings" / "domovoy_typing"

        import domovoy.core.configuration as _cfg_module  # noqa: PLC0415

        fake_cfg = MagicMock()
        fake_cfg.hass_url = "ws://ha.local:8123"
        fake_cfg.hass_access_token = "test-token"
        fake_cfg.get_timezone.return_value = pytz.UTC

        # Use small synthetic datasets for speed
        states = [
            {"entity_id": "light.desk", "state": "off", "attributes": {}},
            {"entity_id": "switch.fan", "state": "on", "attributes": {}},
        ]
        services = {
            "light": {
                "turn_on": {"fields": {}},
                "turn_off": {"fields": {}},
            }
        }

        from domovoy.cli_stubs import generate_stubs  # noqa: PLC0415

        with (
            patch.object(_cfg_module, "load_main_config_from_yaml"),
            patch.object(_cfg_module, "get_main_config", return_value=fake_cfg),
            patch("domovoy.cli_stubs._connect_and_fetch", new=AsyncMock(return_value=(states, services))),
            patch("domovoy.plugins.hass.typing.entities.get_main_config", return_value=fake_cfg),
            patch("domovoy.plugins.hass.typing.services.get_main_config", return_value=fake_cfg),
        ):
            result = asyncio.run(generate_stubs(str(cfg), str(out_dir)))

        assert result.ok, f"Expected ok but got error: {result.error}"
        assert Path(result.entities_path).exists()  # type: ignore[arg-type]
        assert Path(result.services_path).exists()  # type: ignore[arg-type]

        entities_content = Path(result.entities_path).read_text()  # type: ignore[arg-type]
        assert "HassSyntheticDomains" in entities_content
        assert "desk" in entities_content
        assert "fan" in entities_content

        services_content = Path(result.services_path).read_text()  # type: ignore[arg-type]
        assert (
            "HassSyntheticDomainsServiceCalls" in entities_content
            or "HassSyntheticDomainsServiceCalls" in services_content
        )
        assert "turn_on" in services_content or "turn_off" in services_content

    def test_counts_reported_correctly(self, tmp_path: Path) -> None:
        cfg = tmp_path / "config.yml"
        cfg.write_text("app_path: ./apps\napp_suffix: _apps\ntimezone: UTC\n")
        out_dir = tmp_path / "stubs"

        import domovoy.core.configuration as _cfg_module  # noqa: PLC0415

        fake_cfg = _fake_config()

        states = [
            {"entity_id": "light.a", "state": "on", "attributes": {}},
            {"entity_id": "light.b", "state": "off", "attributes": {}},
            {"entity_id": "switch.c", "state": "on", "attributes": {}},
        ]
        services = {
            "light": {"turn_on": {"fields": {}}, "turn_off": {"fields": {}}},
            "switch": {"turn_on": {"fields": {}}},
        }

        from domovoy.cli_stubs import generate_stubs  # noqa: PLC0415

        with (
            patch.object(_cfg_module, "load_main_config_from_yaml"),
            patch.object(_cfg_module, "get_main_config", return_value=fake_cfg),
            patch("domovoy.cli_stubs._connect_and_fetch", new=AsyncMock(return_value=(states, services))),
            patch("domovoy.plugins.hass.typing.entities.generate_stub_file_for_synthetic_entities"),
            patch("domovoy.plugins.hass.typing.services.generate_stub_file_for_synthetic_services"),
            patch("domovoy.plugins.hass.typing.entities.get_main_config", return_value=fake_cfg),
            patch("domovoy.plugins.hass.typing.services.get_main_config", return_value=fake_cfg),
        ):
            result = asyncio.run(generate_stubs(str(cfg), str(out_dir)))

        assert result.ok
        assert result.entity_count == 3
        assert result.domain_count == 2
        assert result.service_count == 3
        assert result.service_domain_count == 2


# ---------------------------------------------------------------------------
# Tests for run_stubs (CLI entrypoint)
# ---------------------------------------------------------------------------


class TestRunStubs:
    def test_run_stubs_success_exit_code(self, tmp_path: Path) -> None:
        from domovoy.cli_stubs import StubsResult, run_stubs  # noqa: PLC0415

        fake_result = StubsResult(
            ok=True,
            entities_path=str(tmp_path / "entities.pyi"),
            services_path=str(tmp_path / "services.pyi"),
            entity_count=10,
            domain_count=3,
            service_count=20,
            service_domain_count=5,
        )

        with patch("domovoy.cli_stubs.generate_stubs", new=AsyncMock(return_value=fake_result)):
            exit_code = run_stubs("config.yml", str(tmp_path / "typings"))

        assert exit_code == 0

    def test_run_stubs_failure_exit_code(self, tmp_path: Path) -> None:
        from domovoy.cli_stubs import StubsResult, run_stubs  # noqa: PLC0415

        fake_result = StubsResult(
            ok=False,
            error="Cannot reach HA",
            hint="Check hass_url in config.yml",
        )

        with patch("domovoy.cli_stubs.generate_stubs", new=AsyncMock(return_value=fake_result)):
            exit_code = run_stubs("config.yml", str(tmp_path / "typings"))

        assert exit_code == 1


# ---------------------------------------------------------------------------
# Tests for CLI argument parsing
# ---------------------------------------------------------------------------


class TestCliParsing:
    def test_stubs_subcommand_exists(self) -> None:
        """``domovoy stubs --help`` should not error."""
        import subprocess  # noqa: PLC0415
        import sys  # noqa: PLC0415

        result = subprocess.run(
            [sys.executable, "-m", "domovoy.cli", "stubs", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        assert "--out" in result.stdout
        assert "--config" in result.stdout
        assert "--timeout" in result.stdout

    def test_stubs_default_out(self) -> None:
        """Stubs command uses ./typings/domovoy_typing as default out dir."""
        import argparse  # noqa: PLC0415

        from domovoy.cli import main  # noqa: PLC0415

        captured_args: list[argparse.Namespace] = []

        def _fake_handler(args: argparse.Namespace) -> int:
            captured_args.append(args)
            return 0

        with patch("domovoy.cli._handle_stubs", side_effect=_fake_handler):
            main(["stubs", "-c", "config.yml"])

        assert len(captured_args) == 1
        assert captured_args[0].out == "./typings/domovoy_typing"
        assert captured_args[0].config == "config.yml"
        assert captured_args[0].connect_timeout == 10.0

    def test_stubs_custom_out(self) -> None:
        import argparse  # noqa: PLC0415

        from domovoy.cli import main  # noqa: PLC0415

        captured_args: list[argparse.Namespace] = []

        def _fake_handler(args: argparse.Namespace) -> int:
            captured_args.append(args)
            return 0

        with patch("domovoy.cli._handle_stubs", side_effect=_fake_handler):
            main(["stubs", "--out", "/my/typings", "--timeout", "15"])

        assert captured_args[0].out == "/my/typings"
        assert captured_args[0].connect_timeout == 15.0


# ---------------------------------------------------------------------------
# Integration with live fake WS server
# ---------------------------------------------------------------------------


class TestLiveWsIntegration:
    """Run generate_stubs against a real fake WebSocket server."""

    def test_generate_stubs_with_fake_ws_server(self, tmp_path: Path) -> None:
        import pytz  # noqa: PLC0415

        cfg = tmp_path / "config.yml"
        cfg.write_text("app_path: ./apps\napp_suffix: _apps\ntimezone: UTC\n")
        out_dir = tmp_path / "stubs"

        import domovoy.core.configuration as _cfg_module  # noqa: PLC0415

        fake_cfg = MagicMock()
        fake_cfg.get_timezone.return_value = pytz.UTC

        async def _run() -> Any:
            from domovoy.cli_stubs import generate_stubs  # noqa: PLC0415

            srv = _FakeHassWsServer(
                states=[
                    {"entity_id": "light.living_room", "state": "on", "attributes": {}},
                    {"entity_id": "switch.fan", "state": "off", "attributes": {}},
                ],
                services={
                    "light": {"turn_on": {"fields": {}}, "turn_off": {"fields": {}}},
                },
            )
            await srv.start()
            fake_cfg.hass_url = srv.url
            fake_cfg.hass_access_token = "any-token"

            try:
                with (
                    patch.object(_cfg_module, "load_main_config_from_yaml"),
                    patch.object(_cfg_module, "get_main_config", return_value=fake_cfg),
                    patch("domovoy.plugins.hass.typing.entities.get_main_config", return_value=fake_cfg),
                    patch("domovoy.plugins.hass.typing.services.get_main_config", return_value=fake_cfg),
                ):
                    return await generate_stubs(str(cfg), str(out_dir), connect_timeout=5.0)
            finally:
                await srv.stop()

        result = asyncio.run(_run())

        assert result.ok, f"Expected ok but got: {result.error}"
        assert result.entity_count == 2
        assert result.domain_count == 2
        assert result.service_count == 2  # turn_on + turn_off
        assert result.service_domain_count == 1  # light

        # Verify files were actually created
        entities_pyi = Path(result.entities_path)  # type: ignore[arg-type]
        services_pyi = Path(result.services_path)  # type: ignore[arg-type]
        assert entities_pyi.exists()
        assert services_pyi.exists()
        assert "living_room" in entities_pyi.read_text()
        assert "turn_on" in services_pyi.read_text()

    def test_generate_stubs_auth_rejected_live_server(self, tmp_path: Path) -> None:
        cfg = tmp_path / "config.yml"
        cfg.write_text("app_path: ./apps\napp_suffix: _apps\ntimezone: UTC\n")
        out_dir = tmp_path / "stubs"

        import domovoy.core.configuration as _cfg_module  # noqa: PLC0415

        fake_cfg = MagicMock()

        async def _run() -> Any:
            from domovoy.cli_stubs import generate_stubs  # noqa: PLC0415

            srv = _FakeHassWsServer(reject_auth=True)
            await srv.start()
            fake_cfg.hass_url = srv.url
            fake_cfg.hass_access_token = "bad-token"

            try:
                with (
                    patch.object(_cfg_module, "load_main_config_from_yaml"),
                    patch.object(_cfg_module, "get_main_config", return_value=fake_cfg),
                ):
                    return await generate_stubs(str(cfg), str(out_dir), connect_timeout=5.0)
            finally:
                await srv.stop()

        result = asyncio.run(_run())
        assert not result.ok
        assert result.error is not None
        assert "token" in result.error.lower() or "rejected" in result.error.lower()
