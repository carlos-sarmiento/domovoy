"""Tests for the attachable async console.

Covers:
- config: disabled by default, socket path default, validation, full round-trip.
- interpreter: expressions, top-level await, exceptions-as-text, incomplete input.
- namespace: apps present, hass/entities exposure, helpers.
- protocol: frame encode/decode round-trip.
- server: socket permissions 0600, stale-socket handling, non-socket refusal,
  client-server round-trip over a temp socket (eval, await, exception, apps).
"""

from __future__ import annotations

import asyncio
import os
import socket
import stat
from pathlib import Path
from typing import Any

import pytest
from serde.yaml import from_yaml

from domovoy.core.configuration import ShellConfig
from domovoy.core.services.shell.interpreter import (
    IncompleteInputError,
    compile_source,
    evaluate,
)
from domovoy.core.services.shell.namespace import build_banner, build_namespace
from domovoy.core.services.shell.protocol import decode_frame, encode_frame
from domovoy.core.services.shell.server import ShellServer


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


def test_shell_disabled_by_default() -> None:
    cfg = ShellConfig()
    assert cfg.enabled is False


def test_shell_socket_path_default() -> None:
    cfg = ShellConfig()
    assert cfg.socket_path == "/var/lib/domovoy/domovoy-shell.sock"


def test_shell_config_validate_rejects_empty_socket_path() -> None:
    cfg = ShellConfig(enabled=True, socket_path="")
    with pytest.raises(ValueError, match=r"shell\.socket_path"):
        cfg.validate()


def test_shell_config_loads_from_yaml() -> None:
    yaml = """
enabled: true
socket_path: /run/domovoy/custom.sock
"""
    cfg = from_yaml(ShellConfig, yaml)
    assert cfg.enabled is True
    assert cfg.socket_path == "/run/domovoy/custom.sock"


def test_shell_config_full_main_config_roundtrip() -> None:
    from domovoy.core.configuration import MainConfig  # noqa: PLC0415

    yaml = """
app_suffix: _apps
timezone: UTC
app_path: ./apps
install_pip_dependencies: false
shell:
  enabled: true
  socket_path: /run/domovoy/dv.sock
"""
    cfg = from_yaml(MainConfig, yaml)
    assert cfg.shell.enabled is True
    assert cfg.shell.socket_path == "/run/domovoy/dv.sock"


def test_shell_defaults_present_when_section_absent() -> None:
    from domovoy.core.configuration import MainConfig  # noqa: PLC0415

    yaml = """
app_suffix: _apps
timezone: UTC
app_path: ./apps
install_pip_dependencies: false
"""
    cfg = from_yaml(MainConfig, yaml)
    assert cfg.shell.enabled is False


# --------------------------------------------------------------------------- #
# Protocol
# --------------------------------------------------------------------------- #


def test_protocol_encode_decode_roundtrip() -> None:
    frame = {"type": "eval", "source": "print('hi')\nx = 1"}
    line = encode_frame(frame)
    assert line.endswith(b"\n")
    assert decode_frame(line.rstrip(b"\n")) == frame


def test_protocol_decode_rejects_non_object() -> None:
    with pytest.raises(ValueError, match="JSON object"):
        decode_frame(b"[1, 2, 3]")


def test_protocol_decode_rejects_bad_json() -> None:
    with pytest.raises(ValueError, match="invalid shell frame"):
        decode_frame(b"{not json")


# --------------------------------------------------------------------------- #
# Interpreter
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_interpreter_evaluates_expression() -> None:
    ns = {"__builtins__": __builtins__, "x": 41}
    out = await evaluate("x + 1", ns)
    assert out.strip() == "42"


@pytest.mark.asyncio
async def test_interpreter_top_level_await() -> None:
    ns = {"__builtins__": __builtins__, "asyncio": asyncio}
    out = await evaluate("await asyncio.sleep(0, result=7)", ns)
    assert out.strip() == "7"


@pytest.mark.asyncio
async def test_interpreter_assignment_persists_in_namespace() -> None:
    ns: dict[str, Any] = {"__builtins__": __builtins__}
    out = await evaluate("y = 10", ns)
    assert out == ""  # assignment echoes nothing
    assert ns["y"] == 10
    out2 = await evaluate("y * 2", ns)
    assert out2.strip() == "20"


@pytest.mark.asyncio
async def test_interpreter_exception_returned_as_traceback() -> None:
    out = await evaluate("1 / 0", {"__builtins__": __builtins__})
    assert "ZeroDivisionError" in out
    assert "division by zero" in out


@pytest.mark.asyncio
async def test_interpreter_exception_in_awaited_coro_returned() -> None:
    ns = {"__builtins__": __builtins__, "asyncio": asyncio}
    src = "async def boom():\n    raise ValueError('nope')\nawait boom()"
    out = await evaluate(src, ns)
    assert "ValueError" in out
    assert "nope" in out


@pytest.mark.asyncio
async def test_interpreter_captures_stdout() -> None:
    out = await evaluate("print('hello world')", {"__builtins__": __builtins__})
    assert "hello world" in out


def test_interpreter_incomplete_input_detected() -> None:
    with pytest.raises(IncompleteInputError):
        compile_source("def f(")


def test_interpreter_syntax_error_raised() -> None:
    with pytest.raises(SyntaxError):
        compile_source("x = = 1")


# --------------------------------------------------------------------------- #
# Fake engine for namespace / server tests
# --------------------------------------------------------------------------- #


class _FakeHassCore:
    def __init__(self, *, connected: bool = True, entities: list[Any] | None = None) -> None:
        self._connected = connected
        self._entities = entities or []

    def is_connected(self) -> bool:
        return self._connected

    def get_all_entities(self) -> list[Any]:
        return self._entities

    def get_state(self, _entity_id: Any) -> Any:
        return None


class _FakeApp:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeEngine:
    def __init__(
        self,
        *,
        apps: dict[str, Any] | None = None,
        hass_core: Any = None,
        hass_plugin: Any = None,
    ) -> None:
        self._apps = apps or {}
        self._hass_core = hass_core
        self._hass_plugin = hass_plugin

    def get_hass_core(self) -> Any:
        return self._hass_core

    def get_running_apps_by_name(self) -> dict[str, Any]:
        return dict(self._apps)

    def get_a_hass_plugin(self) -> Any:
        return self._hass_plugin


# --------------------------------------------------------------------------- #
# Namespace
# --------------------------------------------------------------------------- #


def test_namespace_contains_apps() -> None:
    app = _FakeApp("kitchen")
    engine = _FakeEngine(apps={"kitchen_app": app})
    ns = build_namespace(engine)  # type: ignore[arg-type]
    assert ns["apps"] == {"kitchen_app": app}
    assert ns["app"]("kitchen_app") is app


def test_namespace_app_helper_raises_for_unknown() -> None:
    engine = _FakeEngine(apps={"a": _FakeApp("a")})
    ns = build_namespace(engine)  # type: ignore[arg-type]
    with pytest.raises(KeyError, match="no running app named"):
        ns["app"]("does_not_exist")


def test_namespace_states_helper_reads_hass_core() -> None:
    hass_core = _FakeHassCore(entities=["e1", "e2"])
    engine = _FakeEngine(hass_core=hass_core)
    ns = build_namespace(engine)  # type: ignore[arg-type]
    assert ns["states"]() == ["e1", "e2"]


def test_namespace_states_empty_without_hass() -> None:
    engine = _FakeEngine(hass_core=None)
    ns = build_namespace(engine)  # type: ignore[arg-type]
    assert ns["states"]() == []


def test_namespace_exposes_core_names() -> None:
    engine = _FakeEngine()
    ns = build_namespace(engine)  # type: ignore[arg-type]
    for name in ("engine", "apps", "app", "hass", "entities", "services", "get_state", "asyncio", "datetime"):
        assert name in ns


def test_banner_lists_running_apps_and_hass_state() -> None:
    engine = _FakeEngine(
        apps={"one": _FakeApp("one"), "two": _FakeApp("two")},
        hass_core=_FakeHassCore(connected=True),
    )
    banner = build_banner(engine)  # type: ignore[arg-type]
    assert "one" in banner
    assert "two" in banner
    assert "hass: connected" in banner
    assert "Ctrl-D" in banner


def test_banner_reports_no_hass() -> None:
    engine = _FakeEngine(hass_core=None)
    banner = build_banner(engine)  # type: ignore[arg-type]
    assert "hass: not configured" in banner


# --------------------------------------------------------------------------- #
# Server: socket lifecycle & permissions
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_server_socket_mode_is_0600(tmp_path: Path) -> None:
    sock_path = tmp_path / "shell.sock"
    server = ShellServer(_FakeEngine(), str(sock_path))  # type: ignore[arg-type]
    await server.start()
    try:
        mode = stat.S_IMODE(os.lstat(sock_path).st_mode)
        assert mode == 0o600
        assert stat.S_ISSOCK(os.lstat(sock_path).st_mode)
    finally:
        await server.stop()
    assert not sock_path.exists()  # removed on stop


@pytest.mark.asyncio
async def test_server_removes_stale_socket(tmp_path: Path) -> None:
    sock_path = tmp_path / "stale.sock"
    # Create a leftover socket file (not bound to a live server).
    leftover = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    leftover.bind(str(sock_path))
    leftover.close()
    assert sock_path.exists()

    server = ShellServer(_FakeEngine(), str(sock_path))  # type: ignore[arg-type]
    await server.start()  # should unlink the stale socket and bind fresh
    try:
        assert stat.S_ISSOCK(os.lstat(sock_path).st_mode)
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_server_refuses_non_socket_path(tmp_path: Path) -> None:
    regular_file = tmp_path / "not_a_socket"
    regular_file.write_text("important data")

    server = ShellServer(_FakeEngine(), str(regular_file))  # type: ignore[arg-type]
    with pytest.raises(OSError, match="is not a socket"):
        await server.start()
    # The unrelated file must be left intact.
    assert regular_file.read_text() == "important data"


# --------------------------------------------------------------------------- #
# Server: client-server round-trip over a temp socket
# --------------------------------------------------------------------------- #


async def _connect(sock_path: Path) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_unix_connection(str(sock_path))


async def _send_eval(writer: asyncio.StreamWriter, source: str) -> None:
    writer.write(encode_frame({"type": "eval", "source": source}))
    await writer.drain()


async def _read_frame(reader: asyncio.StreamReader) -> dict[str, Any]:
    line = await reader.readuntil(b"\n")
    return decode_frame(line.rstrip(b"\n"))


@pytest.mark.asyncio
async def test_roundtrip_banner_and_expression(tmp_path: Path) -> None:
    sock_path = tmp_path / "rt.sock"
    server = ShellServer(_FakeEngine(apps={"myapp": _FakeApp("myapp")}), str(sock_path))  # type: ignore[arg-type]
    await server.start()
    try:
        reader, writer = await _connect(sock_path)
        banner = await _read_frame(reader)
        assert banner["type"] == "banner"
        assert "myapp" in banner["text"]

        await _send_eval(writer, "2 + 3")
        result = await _read_frame(reader)
        assert result["status"] == "ok"
        assert result["output"].strip() == "5"

        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_roundtrip_top_level_await(tmp_path: Path) -> None:
    sock_path = tmp_path / "await.sock"
    server = ShellServer(_FakeEngine(), str(sock_path))  # type: ignore[arg-type]
    await server.start()
    try:
        reader, writer = await _connect(sock_path)
        await _read_frame(reader)  # banner
        await _send_eval(writer, "await asyncio.sleep(0, result=123)")
        result = await _read_frame(reader)
        assert result["status"] == "ok"
        assert result["output"].strip() == "123"
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_roundtrip_exception_returns_traceback(tmp_path: Path) -> None:
    sock_path = tmp_path / "err.sock"
    server = ShellServer(_FakeEngine(), str(sock_path))  # type: ignore[arg-type]
    await server.start()
    try:
        reader, writer = await _connect(sock_path)
        await _read_frame(reader)  # banner
        await _send_eval(writer, "raise RuntimeError('kaboom')")
        result = await _read_frame(reader)
        # Errors in evaluated code come back as text; the server never crashes.
        assert result["status"] == "ok"
        assert "RuntimeError" in result["output"]
        assert "kaboom" in result["output"]

        # The server is still alive and serving after the error.
        await _send_eval(writer, "1 + 1")
        result2 = await _read_frame(reader)
        assert result2["output"].strip() == "2"
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_roundtrip_apps_reachable_in_namespace(tmp_path: Path) -> None:
    sock_path = tmp_path / "apps.sock"
    app = _FakeApp("living_room")
    server = ShellServer(_FakeEngine(apps={"lr": app}), str(sock_path))  # type: ignore[arg-type]
    await server.start()
    try:
        reader, writer = await _connect(sock_path)
        await _read_frame(reader)  # banner
        await _send_eval(writer, "app('lr').name")
        result = await _read_frame(reader)
        assert result["status"] == "ok"
        assert result["output"].strip() == "'living_room'"
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_roundtrip_incomplete_then_complete(tmp_path: Path) -> None:
    sock_path = tmp_path / "multi.sock"
    server = ShellServer(_FakeEngine(), str(sock_path))  # type: ignore[arg-type]
    await server.start()
    try:
        reader, writer = await _connect(sock_path)
        await _read_frame(reader)  # banner
        await _send_eval(writer, "def add(a, b):")
        result = await _read_frame(reader)
        assert result["status"] == "incomplete"

        await _send_eval(writer, "def add(a, b):\n    return a + b\nadd(2, 40)")
        result2 = await _read_frame(reader)
        assert result2["status"] == "ok"
        assert result2["output"].strip() == "42"
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_roundtrip_assignment_persists_across_statements(tmp_path: Path) -> None:
    sock_path = tmp_path / "persist.sock"
    server = ShellServer(_FakeEngine(), str(sock_path))  # type: ignore[arg-type]
    await server.start()
    try:
        reader, writer = await _connect(sock_path)
        await _read_frame(reader)  # banner
        await _send_eval(writer, "counter = 100")
        await _read_frame(reader)
        await _send_eval(writer, "counter + 1")
        result = await _read_frame(reader)
        assert result["output"].strip() == "101"
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #


def test_client_resolve_socket_path_override_wins() -> None:
    from domovoy.shell_client import resolve_socket_path  # noqa: PLC0415

    assert resolve_socket_path(None, "/explicit/path.sock") == "/explicit/path.sock"


def test_client_resolve_socket_path_from_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import domovoy.core.configuration as configmod  # noqa: PLC0415
    from domovoy.shell_client import resolve_socket_path  # noqa: PLC0415

    # resolve_socket_path calls the real loader which set_main_config's once; reset first.
    monkeypatch.setattr(configmod, "_main_config", None)
    config_file = tmp_path / "config.yml"
    config_file.write_text(
        "app_suffix: _apps\n"
        "timezone: UTC\n"
        "app_path: ./apps\n"
        "install_pip_dependencies: false\n"
        "shell:\n"
        "  enabled: true\n"
        "  socket_path: /run/domovoy/from-config.sock\n",
    )
    assert resolve_socket_path(str(config_file), None) == "/run/domovoy/from-config.sock"


@pytest.mark.asyncio
async def test_client_repl_roundtrip_against_real_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Drive the client's REPL loop against a real ShellServer over a temp socket."""
    from domovoy.shell_client import _connect_and_run  # noqa: PLC0415

    sock_path = tmp_path / "client.sock"
    server = ShellServer(_FakeEngine(apps={"demo": _FakeApp("demo")}), str(sock_path))  # type: ignore[arg-type]
    await server.start()

    # Feed the REPL two statements then EOF (Ctrl-D).
    lines = iter(["nums = [1, 2, 3]", "sum(nums)"])

    def fake_prompt(_prompt: str) -> str | None:
        try:
            return next(lines)
        except StopIteration:
            return None  # EOF

    monkeypatch.setattr("domovoy.shell_client._prompt_line", fake_prompt)

    try:
        rc = await _connect_and_run(str(sock_path))
    finally:
        await server.stop()

    assert rc == 0
    out = capsys.readouterr().out
    assert "6" in out  # sum([1,2,3])
    assert "demo" in out  # banner listed the running app


@pytest.mark.asyncio
async def test_client_reports_missing_socket(capsys: pytest.CaptureFixture[str]) -> None:
    from domovoy.shell_client import _connect_and_run  # noqa: PLC0415

    rc = await _connect_and_run("/nonexistent/definitely/not/here.sock")
    assert rc == 1
    err = capsys.readouterr().err
    assert "Could not connect" in err


@pytest.mark.asyncio
async def test_server_rejects_unknown_frame_type(tmp_path: Path) -> None:
    sock_path = tmp_path / "unknown.sock"
    server = ShellServer(_FakeEngine(), str(sock_path))  # type: ignore[arg-type]
    await server.start()
    try:
        reader, writer = await _connect(sock_path)
        await _read_frame(reader)  # banner
        writer.write(encode_frame({"type": "bogus"}))
        await writer.drain()
        result = await _read_frame(reader)
        assert result["status"] == "error"
        assert "unknown frame type" in result["output"]
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()
