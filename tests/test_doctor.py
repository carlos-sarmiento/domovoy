"""Tests for `domovoy doctor` environment and connectivity diagnostics."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from domovoy.core.doctor import (
    CheckStatus,
    DoctorResult,
    _check_app_files,
    _check_app_path,
    _check_mcp_token,
    _check_port,
    _check_timezone,
    _check_vault,
    doctor,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _find_check(result: DoctorResult, code: str) -> Any:
    """Return the first check with the given code."""
    for c in result.checks:
        if c.code == code:
            return c
    msg = f"No check with code {code!r}"
    raise KeyError(msg)


# ---------------------------------------------------------------------------
# Config check
# ---------------------------------------------------------------------------


class TestConfigCheck:
    def test_missing_config_file(self, tmp_path: Path) -> None:
        result = asyncio.run(doctor(str(tmp_path / "nonexistent.yml")))
        cfg = _find_check(result, "config")
        assert cfg.status is CheckStatus.FAIL
        assert "Cannot read" in cfg.message

    def test_yaml_syntax_error(self, tmp_path: Path) -> None:
        cfg_file = tmp_path / "config.yml"
        cfg_file.write_text("app_suffix: _apps\n  bad_indent: true\n")
        result = asyncio.run(doctor(str(cfg_file)))
        cfg = _find_check(result, "config")
        assert cfg.status is CheckStatus.FAIL

    def test_valid_config(self, tmp_path: Path) -> None:
        apps_dir = tmp_path / "apps"
        apps_dir.mkdir()
        cfg_file = tmp_path / "config.yml"
        cfg_file.write_text(
            textwrap.dedent(f"""\
                app_suffix: _apps
                app_path: {apps_dir}
                timezone: America/New_York
                install_pip_dependencies: false
                webapi:
                  graphql:
                    auth_required: false
                  webhooks:
                    auth_required: false
            """)
        )
        result = asyncio.run(doctor(str(cfg_file)))
        cfg = _find_check(result, "config")
        assert cfg.status is CheckStatus.PASS

    def test_no_config_skips_config_check(self) -> None:
        result = asyncio.run(doctor(None))
        cfg = _find_check(result, "config")
        assert cfg.status is CheckStatus.SKIP

    def test_unknown_key_in_config(self, tmp_path: Path) -> None:
        cfg_file = tmp_path / "config.yml"
        cfg_file.write_text(
            textwrap.dedent("""\
                app_suffix: _apps
                app_path: /tmp
                timezone: UTC
                install_pip_dependencies: false
                typo_key: bad_value
            """)
        )
        result = asyncio.run(doctor(str(cfg_file)))
        cfg = _find_check(result, "config")
        assert cfg.status is CheckStatus.FAIL
        # The hint or message should mention the unknown key
        text = (cfg.message or "") + (cfg.hint or "")
        assert "typo_key" in text or "unknown" in text.lower()


# ---------------------------------------------------------------------------
# Timezone check
# ---------------------------------------------------------------------------


class TestTimezoneCheck:
    def test_valid_timezone(self, tmp_path: Path) -> None:
        apps_dir = tmp_path / "apps"
        apps_dir.mkdir()
        cfg_file = tmp_path / "config.yml"
        cfg_file.write_text(
            textwrap.dedent(f"""\
                app_suffix: _apps
                app_path: {apps_dir}
                timezone: Europe/London
                install_pip_dependencies: false
                webapi:
                  graphql:
                    auth_required: false
                  webhooks:
                    auth_required: false
            """)
        )
        result = asyncio.run(doctor(str(cfg_file)))
        tz = _find_check(result, "timezone")
        assert tz.status is CheckStatus.PASS
        assert "Europe/London" in tz.message

    def test_invalid_timezone(self, tmp_path: Path) -> None:
        apps_dir = tmp_path / "apps"
        apps_dir.mkdir()
        cfg_file = tmp_path / "config.yml"
        # Note: invalid timezone causes _check_config to return ok=False on the timezone
        # check INSIDE config parse; but it does NOT mark doc as None — the config
        # validator does not validate timezone (that's the separate timezone check).
        # We test via the direct _check_timezone helper.
        cfg_file.write_text(
            textwrap.dedent(f"""\
                app_suffix: _apps
                app_path: {apps_dir}
                timezone: Not/ATimezone
                install_pip_dependencies: false
                webapi:
                  graphql:
                    auth_required: false
                  webhooks:
                    auth_required: false
            """)
        )
        result = asyncio.run(doctor(str(cfg_file)))
        tz = _find_check(result, "timezone")
        assert tz.status is CheckStatus.FAIL
        assert "Not/ATimezone" in tz.message

    def test_timezone_skipped_when_no_config(self) -> None:
        result = asyncio.run(doctor(None))
        tz = _find_check(result, "timezone")
        assert tz.status is CheckStatus.SKIP

    def test_direct_check_none(self) -> None:
        r = _check_timezone(None)
        assert r.status is CheckStatus.SKIP

    def test_direct_check_valid(self) -> None:
        r = _check_timezone("UTC")
        assert r.status is CheckStatus.PASS

    def test_direct_check_invalid(self) -> None:
        r = _check_timezone("Bad/Timezone")
        assert r.status is CheckStatus.FAIL


# ---------------------------------------------------------------------------
# App path check
# ---------------------------------------------------------------------------


class TestAppPathCheck:
    def test_missing_path(self, tmp_path: Path) -> None:
        result = _check_app_path(str(tmp_path / "nonexistent"), "_apps", tmp_path)
        assert result.status is CheckStatus.FAIL
        assert "does not exist" in result.message

    def test_not_a_directory(self, tmp_path: Path) -> None:
        f = tmp_path / "file.txt"
        f.write_text("x")
        result = _check_app_path(str(f), "_apps", tmp_path)
        assert result.status is CheckStatus.FAIL
        assert "not a directory" in result.message

    def test_empty_directory_warns(self, tmp_path: Path) -> None:
        apps = tmp_path / "apps"
        apps.mkdir()
        result = _check_app_path(str(apps), "_apps", tmp_path)
        assert result.status is CheckStatus.WARN
        assert "no *_apps.py files" in result.message

    def test_near_miss_appears_in_hint(self, tmp_path: Path) -> None:
        apps = tmp_path / "apps"
        apps.mkdir()
        (apps / "lighting_app.py").write_text("# near miss")
        result = _check_app_path(str(apps), "_apps", tmp_path)
        assert result.status is CheckStatus.WARN
        assert result.hint is not None
        assert "lighting_app.py" in result.hint

    def test_directory_with_app_files_passes(self, tmp_path: Path) -> None:
        apps = tmp_path / "apps"
        apps.mkdir()
        (apps / "hello_apps.py").write_text("# ok")
        result = _check_app_path(str(apps), "_apps", tmp_path)
        assert result.status is CheckStatus.PASS
        assert "1 app file" in result.message

    def test_skip_when_none(self) -> None:
        result = _check_app_path(None, "_apps", None)
        assert result.status is CheckStatus.SKIP


# ---------------------------------------------------------------------------
# HA connectivity — fake WebSocket server
# ---------------------------------------------------------------------------


class _FakeHassServer:
    """Minimal async WebSocket server that mimics the HA auth handshake."""

    def __init__(
        self,
        *,
        reject_auth: bool = False,
        hang: bool = False,
        servents_present: bool = True,
        ha_version: str = "2024.1.0",
    ) -> None:
        self.reject_auth = reject_auth
        self.hang = hang
        self.servents_present = servents_present
        self.ha_version = ha_version
        self._server: Any = None
        self.host = "127.0.0.1"
        self.port: int = 0

    async def _handle(self, ws: Any, path: str = "/") -> None:
        import json as _json  # noqa: PLC0415

        if self.hang:
            # Simply never respond
            await asyncio.sleep(60)
            return

        # Send auth_required
        await ws.send(_json.dumps({"type": "auth_required", "ha_version": self.ha_version}))

        # Receive auth message
        raw = await ws.recv()
        msg = _json.loads(raw)

        if msg.get("type") == "auth" and not self.reject_auth:
            await ws.send(_json.dumps({"type": "auth_ok", "ha_version": self.ha_version}))
        else:
            await ws.send(_json.dumps({"type": "auth_invalid", "message": "Invalid access token"}))
            return

        # Handle a get_services command for ServEnts check
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
            msg = _json.loads(raw)
            if msg.get("type") == "get_services":
                services: dict = {"homeassistant": {}, "light": {}}
                if self.servents_present:
                    services["servents"] = {"create_entity": {}}
                await ws.send(
                    _json.dumps({"id": msg.get("id", 10), "type": "result", "success": True, "result": services})
                )
        except Exception:  # noqa: BLE001
            pass

    async def start(self) -> None:
        try:
            from websockets.asyncio.server import serve  # noqa: PLC0415
        except ImportError:
            from websockets.server import serve  # type: ignore[no-redef]  # noqa: PLC0415

        self._server = await serve(self._handle, self.host, 0)
        # Get the actual port
        sockets = list(self._server.sockets or [])
        self.port = sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    @property
    def url(self) -> str:
        return f"ws://{self.host}:{self.port}"


@pytest.fixture
def event_loop():
    """Provide a fresh event loop for each test."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


async def _run_ha_checks(
    hass_url: str | None,
    token: str | None = "test-token",  # noqa: S107
    timeout: float = 3.0,
) -> DoctorResult:
    """Run HA connectivity checks and return a DoctorResult with those findings."""
    from domovoy.core.doctor import _check_ha_connectivity  # noqa: PLC0415

    reach, auth, servents = await _check_ha_connectivity(
        hass_url,
        token,
        connect_timeout=timeout,
    )
    result = DoctorResult()
    result.checks.append(reach)
    if auth is not None:
        result.checks.append(auth)
    if servents is not None:
        result.checks.append(servents)
    return result


class TestHaConnectivity:
    def test_ha_not_configured(self) -> None:
        result = asyncio.run(_run_ha_checks(None, None))
        r = _find_check(result, "ha_reachability")
        assert r.status is CheckStatus.SKIP

    def test_ha_unreachable(self) -> None:
        # Port 1 should be unreachable on any host
        result = asyncio.run(_run_ha_checks("ws://127.0.0.1:1", "token", timeout=1.0))
        r = _find_check(result, "ha_reachability")
        assert r.status is CheckStatus.FAIL
        assert "ha_auth" not in [c.code for c in result.checks if c.status is not CheckStatus.SKIP]

    def test_ha_reachable_auth_ok(self) -> None:
        async def _run() -> DoctorResult:
            srv = _FakeHassServer(servents_present=True)
            await srv.start()
            try:
                return await _run_ha_checks(srv.url, "good-token")
            finally:
                await srv.stop()

        result = asyncio.run(_run())
        reach = _find_check(result, "ha_reachability")
        auth = _find_check(result, "ha_auth")
        assert reach.status is CheckStatus.PASS
        assert auth.status is CheckStatus.PASS
        # HA version appears in message
        assert "2024.1.0" in reach.message

    def test_ha_reachable_auth_fail(self) -> None:
        async def _run() -> DoctorResult:
            srv = _FakeHassServer(reject_auth=True)
            await srv.start()
            try:
                return await _run_ha_checks(srv.url, "bad-token")
            finally:
                await srv.stop()

        result = asyncio.run(_run())
        reach = _find_check(result, "ha_reachability")
        auth = _find_check(result, "ha_auth")
        # Reachability PASSES — host was reachable
        assert reach.status is CheckStatus.PASS
        # But auth FAILS — bad token
        assert auth.status is CheckStatus.FAIL
        assert auth.hint is not None
        assert "long-lived" in auth.hint.lower() or "token" in auth.hint.lower()

    def test_ha_unreachable_auth_is_skipped(self) -> None:
        result = asyncio.run(_run_ha_checks("ws://127.0.0.1:1", "token", timeout=0.5))
        # auth check should be skip (host was unreachable)
        auth_checks = [c for c in result.checks if c.code == "ha_auth"]
        for ac in auth_checks:
            assert ac.status is CheckStatus.SKIP

    def test_servents_present(self) -> None:
        async def _run() -> DoctorResult:
            srv = _FakeHassServer(servents_present=True)
            await srv.start()
            try:
                return await _run_ha_checks(srv.url, "tok")
            finally:
                await srv.stop()

        result = asyncio.run(_run())
        s = _find_check(result, "servents")
        assert s.status is CheckStatus.PASS

    def test_servents_absent(self) -> None:
        async def _run() -> DoctorResult:
            srv = _FakeHassServer(servents_present=False)
            await srv.start()
            try:
                return await _run_ha_checks(srv.url, "tok")
            finally:
                await srv.stop()

        result = asyncio.run(_run())
        s = _find_check(result, "servents")
        assert s.status is CheckStatus.WARN
        assert s.hint is not None


# ---------------------------------------------------------------------------
# Vault check
# ---------------------------------------------------------------------------


class TestVaultCheck:
    def test_no_secrets_config_skips(self) -> None:
        result = _check_vault(None, None, None)
        assert result.status is CheckStatus.SKIP

    def test_missing_secrets_file(self, tmp_path: Path) -> None:
        result = _check_vault(str(tmp_path / "missing.yml"), None, tmp_path)
        assert result.status is CheckStatus.FAIL
        assert "does not exist" in result.message

    def test_plain_secrets_file_passes(self, tmp_path: Path) -> None:
        sf = tmp_path / "secrets.yml"
        sf.write_text("api_key: my-secret\n")
        result = _check_vault(str(sf), None, tmp_path)
        assert result.status is CheckStatus.PASS

    def test_encrypted_secrets_with_correct_key(self, tmp_path: Path) -> None:
        from domovoy.core.services.secrets.crypto import (  # noqa: PLC0415
            encrypt_data,
            generate_fernet_key,
        )

        key = generate_fernet_key()
        plaintext = "api_key: my-secret\n"
        encrypted = encrypt_data(plaintext, fernet_key=key)

        sf = tmp_path / "secrets.yml"
        sf.write_text(encrypted)

        # Pass via env var
        old = os.environ.get("DOMOVOY_VAULT_KEY")
        os.environ["DOMOVOY_VAULT_KEY"] = key
        try:
            result = _check_vault(str(sf), None, tmp_path)
        finally:
            if old is None:
                del os.environ["DOMOVOY_VAULT_KEY"]
            else:
                os.environ["DOMOVOY_VAULT_KEY"] = old

        assert result.status is CheckStatus.PASS

    def test_encrypted_secrets_with_wrong_key_fails(self, tmp_path: Path) -> None:
        from domovoy.core.services.secrets.crypto import (  # noqa: PLC0415
            encrypt_data,
            generate_fernet_key,
        )

        good_key = generate_fernet_key()
        bad_key = generate_fernet_key()
        plaintext = "api_key: my-secret\n"
        encrypted = encrypt_data(plaintext, fernet_key=good_key)

        sf = tmp_path / "secrets.yml"
        sf.write_text(encrypted)

        old = os.environ.get("DOMOVOY_VAULT_KEY")
        os.environ["DOMOVOY_VAULT_KEY"] = bad_key
        try:
            result = _check_vault(str(sf), None, tmp_path)
        finally:
            if old is None:
                del os.environ["DOMOVOY_VAULT_KEY"]
            else:
                os.environ["DOMOVOY_VAULT_KEY"] = old

        assert result.status is CheckStatus.FAIL

    def test_encrypted_secrets_without_key_fails(self, tmp_path: Path) -> None:
        from domovoy.core.services.secrets.crypto import (  # noqa: PLC0415
            encrypt_data,
            generate_fernet_key,
        )

        key = generate_fernet_key()
        plaintext = "api_key: my-secret\n"
        encrypted = encrypt_data(plaintext, fernet_key=key)

        sf = tmp_path / "secrets.yml"
        sf.write_text(encrypted)

        # Run with a clean env that has no vault key vars
        from unittest import mock  # noqa: PLC0415

        with mock.patch.dict(os.environ, {}, clear=True):
            for k in ("DOMOVOY_VAULT_KEY", "DOMOVOY_VAULT_PASSWORD_FILE"):
                os.environ.pop(k, None)
            result = _check_vault(str(sf), None, tmp_path)

        assert result.status is CheckStatus.FAIL

    def test_password_file_based_decryption(self, tmp_path: Path) -> None:
        from domovoy.core.services.secrets.crypto import encrypt_data  # noqa: PLC0415

        password = "my-vault-password"
        plaintext = "api_key: secret\n"
        encrypted = encrypt_data(plaintext, password=password)

        sf = tmp_path / "secrets.yml"
        sf.write_text(encrypted)

        pf = tmp_path / ".vault_pass"
        pf.write_text(password)

        with __import__("unittest.mock", fromlist=["patch"]).patch.dict(os.environ, {}, clear=True):
            os.environ.pop("DOMOVOY_VAULT_KEY", None)
            os.environ.pop("DOMOVOY_VAULT_PASSWORD_FILE", None)
            result = _check_vault(str(sf), str(pf), tmp_path)

        assert result.status is CheckStatus.PASS


# ---------------------------------------------------------------------------
# Port check
# ---------------------------------------------------------------------------


class TestPortCheck:
    def test_available_port_passes(self) -> None:
        # Find a free port
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        result = _check_port(address="127.0.0.1", port=port, server_enabled=True)
        assert result.status is CheckStatus.PASS
        assert str(port) in result.message

    def test_port_in_use_fails(self) -> None:
        # Bind a port, then check doctor sees it as taken
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            port = s.getsockname()[1]
            result = _check_port(address="127.0.0.1", port=port, server_enabled=True)
        # After block, port should be released — but during it, it must fail
        assert result.status is CheckStatus.FAIL
        assert str(port) in result.message
        assert result.hint is not None

    def test_server_disabled_skips(self) -> None:
        result = _check_port(address="127.0.0.1", port=8081, server_enabled=False)
        assert result.status is CheckStatus.SKIP


# ---------------------------------------------------------------------------
# MCP token check
# ---------------------------------------------------------------------------


class TestMcpTokenCheck:
    def test_mcp_disabled_skips(self) -> None:
        result = _check_mcp_token(mcp_enabled=False, mcp_auth_required=True, mcp_auth_token=None)
        assert result.status is CheckStatus.SKIP

    def test_auth_not_required_skips(self) -> None:
        result = _check_mcp_token(mcp_enabled=True, mcp_auth_required=False, mcp_auth_token=None)
        assert result.status is CheckStatus.SKIP

    def test_token_set_passes(self) -> None:
        result = _check_mcp_token(mcp_enabled=True, mcp_auth_required=True, mcp_auth_token="my-token")  # noqa: S106
        assert result.status is CheckStatus.PASS

    def test_token_missing_fails(self) -> None:
        result = _check_mcp_token(mcp_enabled=True, mcp_auth_required=True, mcp_auth_token=None)
        assert result.status is CheckStatus.FAIL
        assert result.hint is not None


# ---------------------------------------------------------------------------
# App files check
# ---------------------------------------------------------------------------

_VALID_APP = textwrap.dedent(
    """\
    from dataclasses import dataclass

    from domovoy.applications import AppBase, AppConfigBase
    from domovoy.applications.registration import register_app


    @dataclass(kw_only=True)
    class MyConfig(AppConfigBase):
        name: str = "hi"


    class MyApp(AppBase[MyConfig]):
        async def initialize(self) -> None:
            pass


    register_app(app_class=MyApp, app_name="valid_app", config=MyConfig(name="ok"))
    """
)

_SYNTAX_ERROR_APP = "def broken(:\n    pass\n"

_DUPLICATE_APP = textwrap.dedent(
    """\
    from domovoy.applications import AppBase, EmptyAppConfig
    from domovoy.applications.registration import register_app


    class DupApp(AppBase[EmptyAppConfig]):
        async def initialize(self) -> None:
            pass


    register_app(app_class=DupApp, app_name="valid_app")
    """
)


class TestAppFilesCheck:
    def test_no_path_skips(self) -> None:
        result, names, count = _check_app_files(None, "_apps", None)
        assert result.status is CheckStatus.SKIP
        assert names == []
        assert count == 0

    def test_valid_app_passes(self, tmp_path: Path) -> None:
        (tmp_path / "hello_apps.py").write_text(_VALID_APP)
        result, names, count = _check_app_files(str(tmp_path), "_apps", tmp_path)
        assert result.status is CheckStatus.PASS
        assert "valid_app" in names
        assert count == 1

    def test_syntax_error_fails(self, tmp_path: Path) -> None:
        (tmp_path / "broken_apps.py").write_text(_SYNTAX_ERROR_APP)
        result, names, count = _check_app_files(str(tmp_path), "_apps", tmp_path)
        assert result.status is CheckStatus.FAIL
        assert result.hint is not None
        assert "broken_apps.py" in result.hint

    def test_duplicate_app_name_fails(self, tmp_path: Path) -> None:
        (tmp_path / "first_apps.py").write_text(_VALID_APP)
        (tmp_path / "second_apps.py").write_text(_DUPLICATE_APP)
        result, names, count = _check_app_files(str(tmp_path), "_apps", tmp_path)
        assert result.status is CheckStatus.FAIL
        assert result.hint is not None
        assert "Duplicate" in result.hint

    def test_no_app_files_is_skip_not_fail(self, tmp_path: Path) -> None:
        # empty directory — app_path check handles 'no files'; app_files gets to run
        result, names, count = _check_app_files(str(tmp_path), "_apps", tmp_path)
        assert result.status is CheckStatus.PASS
        assert count == 0


# ---------------------------------------------------------------------------
# Doctor result shape
# ---------------------------------------------------------------------------


class TestDoctorResult:
    def test_ok_when_no_failures(self) -> None:
        from domovoy.core.doctor import CheckResult, DoctorResult  # noqa: PLC0415

        r = DoctorResult()
        r.checks = [
            CheckResult(code="config", status=CheckStatus.PASS, message="ok"),
            CheckResult(code="timezone", status=CheckStatus.SKIP, message="skipped"),
        ]
        assert r.ok is True

    def test_not_ok_when_fail(self) -> None:
        from domovoy.core.doctor import CheckResult, DoctorResult  # noqa: PLC0415

        r = DoctorResult()
        r.checks = [
            CheckResult(code="config", status=CheckStatus.FAIL, message="bad"),
        ]
        assert r.ok is False

    def test_to_dict_shape(self) -> None:
        from domovoy.core.doctor import CheckResult, DoctorResult  # noqa: PLC0415

        r = DoctorResult()
        r.checks = [
            CheckResult(code="config", status=CheckStatus.PASS, message="ok", hint="some hint"),
        ]
        r.app_names = ["my_app"]
        r.files_checked = 1

        d = r.to_dict()
        assert d["ok"] is True
        assert d["files_checked"] == 1
        assert d["app_names"] == ["my_app"]
        assert isinstance(d["checks"], list)
        check_d = d["checks"][0]
        assert check_d["code"] == "config"
        assert check_d["status"] == "pass"
        assert check_d["message"] == "ok"
        assert check_d["hint"] == "some hint"


# ---------------------------------------------------------------------------
# Full doctor() integration with a minimal config
# ---------------------------------------------------------------------------


class TestDoctorIntegration:
    def test_all_checks_present_no_config(self) -> None:
        """doctor(None) must include a check for every expected code."""
        result = asyncio.run(doctor(None))
        codes = {c.code for c in result.checks}
        expected = {
            "config",
            "timezone",
            "app_path",
            "ha_reachability",
            "ha_auth",
            "servents",
            "vault",
            "port",
            "mcp_token",
            "app_files",
        }
        assert expected == codes

    def test_valid_minimal_config_no_ha(self, tmp_path: Path) -> None:
        apps_dir = tmp_path / "apps"
        apps_dir.mkdir()
        (apps_dir / "hello_apps.py").write_text(_VALID_APP)
        cfg_file = tmp_path / "config.yml"
        cfg_file.write_text(
            textwrap.dedent(f"""\
                app_suffix: _apps
                app_path: {apps_dir}
                timezone: UTC
                install_pip_dependencies: false
                webapi:
                  graphql:
                    auth_required: false
                  webhooks:
                    auth_required: false
            """)
        )
        result = asyncio.run(doctor(str(cfg_file)))
        assert _find_check(result, "config").status is CheckStatus.PASS
        assert _find_check(result, "timezone").status is CheckStatus.PASS
        assert _find_check(result, "app_path").status is CheckStatus.PASS
        assert _find_check(result, "ha_reachability").status is CheckStatus.SKIP
        assert _find_check(result, "vault").status is CheckStatus.SKIP
        assert _find_check(result, "mcp_token").status is CheckStatus.SKIP
        assert _find_check(result, "app_files").status is CheckStatus.PASS


# ---------------------------------------------------------------------------
# CLI integration (subprocess)
# ---------------------------------------------------------------------------


class TestDoctorCli:
    def test_doctor_help(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "domovoy.cli", "doctor", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        assert "doctor" in result.stdout or "diagnostics" in result.stdout.lower()

    def test_doctor_no_config_json(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "domovoy.cli", "doctor", "--no-config", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        # Should exit 0 (all SKIPs are not failures, OK)
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert "ok" in data
        assert "checks" in data
        assert isinstance(data["checks"], list)

    def test_doctor_missing_config_exits_1(self, tmp_path: Path) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "domovoy.cli", "doctor", "-c", str(tmp_path / "nonexistent.yml")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1

    def test_doctor_valid_config_passes(self, tmp_path: Path) -> None:
        apps_dir = tmp_path / "apps"
        apps_dir.mkdir()
        (apps_dir / "hello_apps.py").write_text(_VALID_APP)
        cfg_file = tmp_path / "config.yml"
        cfg_file.write_text(
            textwrap.dedent(f"""\
                app_suffix: _apps
                app_path: {apps_dir}
                timezone: UTC
                install_pip_dependencies: false
                webapi:
                  graphql:
                    auth_required: false
                  webhooks:
                    auth_required: false
            """)
        )
        result = subprocess.run(
            [sys.executable, "-m", "domovoy.cli", "doctor", "-c", str(cfg_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0

    def test_doctor_json_shape(self, tmp_path: Path) -> None:
        apps_dir = tmp_path / "apps"
        apps_dir.mkdir()
        cfg_file = tmp_path / "config.yml"
        cfg_file.write_text(
            textwrap.dedent(f"""\
                app_suffix: _apps
                app_path: {apps_dir}
                timezone: UTC
                install_pip_dependencies: false
                webapi:
                  graphql:
                    auth_required: false
                  webhooks:
                    auth_required: false
            """)
        )
        result = subprocess.run(
            [sys.executable, "-m", "domovoy.cli", "doctor", "-c", str(cfg_file), "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data["ok"] is True
        assert isinstance(data["checks"], list)
        for check in data["checks"]:
            assert "code" in check
            assert "status" in check
            assert "message" in check

    def test_doctor_human_output_shows_pass_fail(self, tmp_path: Path) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "domovoy.cli", "doctor", "--no-config"],
            capture_output=True,
            text=True,
            check=False,
        )
        # All checks should be SKIP; result is OK
        assert result.returncode == 0
        assert "[SKIP]" in result.stdout or "skip" in result.stdout.lower()
        assert "Doctor summary" in result.stdout

    def test_doctor_bad_vault_key_fails(self, tmp_path: Path) -> None:
        from domovoy.core.services.secrets.crypto import (  # noqa: PLC0415
            encrypt_data,
            generate_fernet_key,
        )

        apps_dir = tmp_path / "apps"
        apps_dir.mkdir()
        good_key = generate_fernet_key()
        sf = tmp_path / "secrets.yml"
        sf.write_text(encrypt_data("api: val\n", fernet_key=good_key))

        cfg_file = tmp_path / "config.yml"
        cfg_file.write_text(
            textwrap.dedent(f"""\
                app_suffix: _apps
                app_path: {apps_dir}
                timezone: UTC
                install_pip_dependencies: false
                secrets:
                  file: {sf}
                webapi:
                  graphql:
                    auth_required: false
                  webhooks:
                    auth_required: false
            """)
        )
        env = {**os.environ, "DOMOVOY_VAULT_KEY": generate_fernet_key()}
        result = subprocess.run(
            [sys.executable, "-m", "domovoy.cli", "doctor", "-c", str(cfg_file)],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        assert result.returncode == 1
        # vault FAIL should appear
        assert "[FAIL]" in result.stdout

    def test_doctor_port_in_use_fails(self, tmp_path: Path) -> None:
        apps_dir = tmp_path / "apps"
        apps_dir.mkdir()
        # Use a socket to bind a port so doctor sees it as taken
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            port = sock.getsockname()[1]

            cfg_file = tmp_path / "config.yml"
            cfg_file.write_text(
                textwrap.dedent(f"""\
                    app_suffix: _apps
                    app_path: {apps_dir}
                    timezone: UTC
                    install_pip_dependencies: false
                    webapi:
                      port: {port}
                      address: 127.0.0.1
                      auth_token: fake-token
                """)
            )
            result = subprocess.run(
                [sys.executable, "-m", "domovoy.cli", "doctor", "-c", str(cfg_file)],
                capture_output=True,
                text=True,
                check=False,
            )
        assert result.returncode == 1
        assert "[FAIL]" in result.stdout
