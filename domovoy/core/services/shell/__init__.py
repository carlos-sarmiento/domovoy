"""Attachable async console service.

An opt-in, config-gated in-process Python REPL served over a UNIX domain socket.
See ``ShellConfig`` for the security model and ``server.ShellServer`` for the
implementation.
"""

from __future__ import annotations

from domovoy.core.services.shell.server import ShellServer

__all__ = ["ShellServer"]
