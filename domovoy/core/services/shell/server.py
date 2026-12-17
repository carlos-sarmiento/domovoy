"""UNIX-socket REPL server for the attachable console.

Opt-in, config-gated (default OFF). Listens on a UNIX domain socket — never TCP.
The socket file is created with mode 0600 so only the process owner may connect;
that filesystem permission is the entire authentication boundary (see
``ShellConfig`` for the reasoning). The socket is unlinked on stop.

Each connection gets its own namespace and a single-threaded read/eval/respond
loop. Because evaluation runs on the engine's event loop, a blocking statement
stalls the engine — accepted and documented for a debug tool.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import socket
import stat
from pathlib import Path
from typing import TYPE_CHECKING

from domovoy.core.logging import get_logger
from domovoy.core.services.shell.interpreter import IncompleteInputError, evaluate
from domovoy.core.services.shell.namespace import build_banner, build_namespace
from domovoy.core.services.shell.protocol import (
    MAX_FRAME_BYTES,
    decode_frame,
    encode_frame,
)

if TYPE_CHECKING:
    from domovoy.core.engine.engine import AppEngine

_logcore = get_logger(__name__)

# Owner read/write only. This is the authentication boundary.
_SOCKET_MODE = stat.S_IRUSR | stat.S_IWUSR  # 0o600


class ShellServer:
    """Serves the in-engine REPL over a UNIX domain socket."""

    def __init__(self, engine: AppEngine, socket_path: str) -> None:
        self._engine = engine
        self._socket_path = Path(socket_path)
        self._server: asyncio.AbstractServer | None = None

    @property
    def socket_path(self) -> Path:
        return self._socket_path

    async def start(self) -> None:
        """Bind the socket and begin serving. Raises on an unusable path."""
        self._prepare_socket_path()

        # Bind the socket ourselves so we can chmod it to 0600 BEFORE it accepts
        # connections. asyncio.start_unix_server would create it world-accessible
        # for a window; pre-binding + fchmod on the fd closes that window.
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            # Tighten the umask influence: chmod the fd's target after bind.
            sock.bind(str(self._socket_path))
            os.chmod(self._socket_path, _SOCKET_MODE)  # noqa: PTH101 - need path-mode chmod on the bound socket
        except OSError:
            sock.close()
            raise

        # limit bounds a single readuntil() line; keep it at MAX_FRAME_BYTES so a
        # legitimately large statement is accepted and only truly abusive input trips it.
        self._server = await asyncio.start_unix_server(
            self._handle_client,
            sock=sock,
            limit=MAX_FRAME_BYTES,
        )
        _logcore.warning(
            "Attachable console ENABLED on UNIX socket {path} (mode 0600). "
            "Anyone able to open this socket can run arbitrary code in the engine.",
            path=str(self._socket_path),
        )

    async def stop(self) -> None:
        """Stop serving and remove the socket file."""
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        with contextlib.suppress(FileNotFoundError):
            self._socket_path.unlink()
        _logcore.info("Attachable console stopped; socket {path} removed", path=str(self._socket_path))

    def _prepare_socket_path(self) -> None:
        """Ensure the parent dir exists and clear a stale socket at the path.

        A pre-existing *socket* is treated as stale and unlinked — a previous
        Domovoy that did not shut down cleanly leaves one behind, and refusing to
        start would strand the operator. A pre-existing path that is NOT a socket
        (a regular file, dir, symlink) is refused: silently unlinking it could
        destroy unrelated data.
        """
        parent = self._socket_path.parent
        parent.mkdir(parents=True, exist_ok=True)

        try:
            st = os.lstat(self._socket_path)
        except FileNotFoundError:
            return
        except OSError as exc:
            msg = f"cannot stat shell socket path {self._socket_path}: {exc}"
            raise OSError(msg) from exc

        if not stat.S_ISSOCK(st.st_mode):
            msg = (
                f"shell.socket_path {self._socket_path} exists and is not a socket "
                f"(mode {stat.filemode(st.st_mode)}); refusing to remove it. "
                "Point shell.socket_path elsewhere or delete the file yourself."
            )
            raise OSError(msg)

        # Stale socket from a prior run — remove it so bind() succeeds.
        _logcore.warning("Removing stale shell socket at {path}", path=str(self._socket_path))
        with contextlib.suppress(FileNotFoundError):
            self._socket_path.unlink()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = "unix-peer"
        _logcore.info("Console client connected ({peer})", peer=peer)
        # One namespace per connection so assignments persist across statements.
        # It reflects the app/hass registry at connect time; app() and get_state()
        # re-resolve the live registry on each call so hot reloads are picked up.
        namespace = build_namespace(self._engine)
        try:
            await self._write(writer, {"type": "banner", "text": build_banner(self._engine)})
            while True:
                try:
                    line = await reader.readuntil(b"\n")
                except asyncio.IncompleteReadError:
                    break  # client closed (Ctrl-D)
                except asyncio.LimitOverrunError:
                    await self._write(
                        writer,
                        {"type": "result", "status": "error", "output": "frame exceeded read buffer; disconnecting"},
                    )
                    break

                if len(line) > MAX_FRAME_BYTES:
                    await self._write(
                        writer,
                        {"type": "result", "status": "error", "output": "frame too large; disconnecting"},
                    )
                    break

                try:
                    frame = decode_frame(line.rstrip(b"\n"))
                except ValueError as exc:
                    await self._write(writer, {"type": "result", "status": "error", "output": str(exc)})
                    continue

                if frame.get("type") != "eval":
                    await self._write(
                        writer,
                        {"type": "result", "status": "error", "output": f"unknown frame type {frame.get('type')!r}"},
                    )
                    continue

                source = frame.get("source", "")
                await self._eval_and_respond(writer, source, namespace)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()
            _logcore.info("Console client disconnected ({peer})", peer=peer)

    async def _eval_and_respond(
        self,
        writer: asyncio.StreamWriter,
        source: str,
        namespace: dict,
    ) -> None:
        if not source.strip():
            await self._write(writer, {"type": "result", "status": "ok", "output": ""})
            return
        try:
            output = await evaluate(source, namespace)
        except IncompleteInputError:
            await self._write(writer, {"type": "result", "status": "incomplete", "output": ""})
            return
        except SyntaxError:
            import traceback  # noqa: PLC0415

            await self._write(
                writer,
                {"type": "result", "status": "error", "output": traceback.format_exc()},
            )
            return
        await self._write(writer, {"type": "result", "status": "ok", "output": output})

    async def _write(self, writer: asyncio.StreamWriter, obj: dict) -> None:
        try:
            writer.write(encode_frame(obj))
            await writer.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            if isinstance(exc, OSError) and exc.errno not in (errno.EPIPE, errno.ECONNRESET):
                raise
