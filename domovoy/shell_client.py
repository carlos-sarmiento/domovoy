"""Client for the attachable async console.

``domovoy shell`` connects to the engine's UNIX domain socket and runs a
line-oriented REPL. The client is intentionally thin: it reads lines, ships the
accumulated source to the server, and prints whatever comes back. Statement
completeness is decided server-side (see the ``incomplete`` frame status) so the
interpreter semantics live in exactly one place.

Ctrl-D (EOF) at the primary prompt exits cleanly; Ctrl-C abandons the current
(possibly multi-line) input and returns to a fresh prompt.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path

from domovoy.core.services.shell.protocol import decode_frame, encode_frame

_PRIMARY_PROMPT = ">>> "
_CONTINUATION_PROMPT = "... "


def resolve_socket_path(config_path: str | None, socket_override: str | None) -> str:
    """Resolve the socket path from an explicit override or the config file.

    Priority: ``--socket`` flag > ``shell.socket_path`` in the config > default.
    Raises ``SystemExit``-friendly ``ValueError`` on an unreadable/invalid config.
    """
    if socket_override:
        return socket_override

    from domovoy.core.config_errors import ConfigDiagnosticError  # noqa: PLC0415
    from domovoy.core.configuration import get_main_config, load_main_config_from_yaml  # noqa: PLC0415

    path = Path(config_path or "config.yml").resolve()
    try:
        text = path.read_text()
    except OSError as exc:
        msg = f"cannot read config file {path}: {exc}"
        raise ValueError(msg) from exc

    try:
        load_main_config_from_yaml(text, str(path))
    except ConfigDiagnosticError as exc:
        raise ValueError(exc.render()) from exc

    return get_main_config().shell.socket_path


async def _read_frame(reader: asyncio.StreamReader) -> dict | None:
    try:
        line = await reader.readuntil(b"\n")
    except asyncio.IncompleteReadError, asyncio.LimitOverrunError:
        return None
    if not line:
        return None
    with contextlib.suppress(ValueError):
        return decode_frame(line.rstrip(b"\n"))
    return None


async def _run_repl(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> int:
    # Banner first.
    banner = await _read_frame(reader)
    if banner is not None and banner.get("type") == "banner":
        print(banner.get("text", ""))  # noqa: T201

    loop = asyncio.get_running_loop()
    buffer: list[str] = []

    while True:
        prompt = _CONTINUATION_PROMPT if buffer else _PRIMARY_PROMPT
        try:
            # Read stdin without blocking the event loop (needed so the socket
            # write/drain below stays responsive).
            line = await loop.run_in_executor(None, _prompt_line, prompt)
        except KeyboardInterrupt:
            print()  # noqa: T201
            buffer.clear()
            continue

        if line is None:  # EOF (Ctrl-D)
            if buffer:
                # Ctrl-D mid-block submits what we have (mirrors CPython).
                line = ""
            else:
                print()  # noqa: T201
                return 0

        buffer.append(line)
        source = "\n".join(buffer)

        writer.write(encode_frame({"type": "eval", "source": source}))
        try:
            await writer.drain()
        except BrokenPipeError, ConnectionResetError:
            print("Connection to engine lost.", file=sys.stderr)  # noqa: T201
            return 1

        frame = await _read_frame(reader)
        if frame is None:
            print("Connection to engine closed.", file=sys.stderr)  # noqa: T201
            return 1

        status = frame.get("status")
        if status == "incomplete":
            continue  # keep reading continuation lines; buffer retained
        buffer.clear()
        output = frame.get("output", "")
        if output:
            sys.stdout.write(output)
            if not output.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()


def _prompt_line(prompt: str) -> str | None:
    """Blocking stdin read used off-loop. Returns None on EOF."""
    try:
        return input(prompt)
    except EOFError:
        return None


async def _connect_and_run(socket_path: str) -> int:
    from domovoy.core.services.shell.protocol import MAX_FRAME_BYTES  # noqa: PLC0415

    try:
        reader, writer = await asyncio.open_unix_connection(socket_path, limit=MAX_FRAME_BYTES)
    except FileNotFoundError, ConnectionRefusedError:
        print(  # noqa: T201
            f"Could not connect to Domovoy console at {socket_path}.\n"
            "Is Domovoy running with shell.enabled: true and this socket path?",
            file=sys.stderr,
        )
        return 1
    except OSError as exc:
        print(f"Error connecting to {socket_path}: {exc}", file=sys.stderr)  # noqa: T201
        return 1

    try:
        return await _run_repl(reader, writer)
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


def run_shell_client(config_path: str | None, socket_override: str | None) -> int:
    """Entry point for ``domovoy shell``. Returns a process exit code."""
    try:
        socket_path = resolve_socket_path(config_path, socket_override)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)  # noqa: T201
        return 2

    try:
        return asyncio.run(_connect_and_run(socket_path))
    except KeyboardInterrupt:
        return 0
