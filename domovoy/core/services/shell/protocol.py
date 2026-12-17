r"""Wire protocol for the attachable async console.

The client and the in-engine server exchange newline-delimited JSON frames over
a UNIX domain socket. Newline framing is chosen deliberately: statement source
and result text are UTF-8 and may contain arbitrary bytes, so the payload is
JSON-encoded (which escapes newlines) and a single ``\\n`` terminates each frame.
This keeps ``asyncio.StreamReader.readline`` sufficient on both sides — no
length-prefix bookkeeping — while staying binary-safe.

Frame shapes (a frame is one JSON object):

Client -> server:
    {"type": "eval", "source": "<python source>"}

Server -> client:
    {"type": "banner", "text": "..."}                       # sent once on connect
    {"type": "result", "status": "ok"|"error"|"incomplete",
     "output": "<stdout/repr/traceback text>"}

``status: "incomplete"`` tells a line-oriented client that the source compiled
to an incomplete statement (e.g. an unterminated ``def``), so it should keep
reading continuation lines before sending. Compilation happens server-side so
the client stays a dumb pipe and the exact interpreter semantics live in one
place.
"""

from __future__ import annotations

import json
from typing import Any

# Terminator for every frame. A frame is ``json.dumps(obj)`` followed by this.
FRAME_TERMINATOR = b"\n"

# Guard against a pathological/hostile peer sending an unbounded line. 8 MiB is
# far more than any real REPL statement while still bounding memory.
MAX_FRAME_BYTES = 8 * 1024 * 1024


def encode_frame(obj: dict[str, Any]) -> bytes:
    """Serialize a frame object to bytes ready to write to the stream."""
    return json.dumps(obj, ensure_ascii=False).encode("utf-8") + FRAME_TERMINATOR


def decode_frame(line: bytes) -> dict[str, Any]:
    """Parse a single received line (without the trailing newline) into a frame.

    Raises:
        ValueError: if the payload is not valid JSON or not a JSON object.

    """
    try:
        obj = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        msg = f"invalid shell frame: {exc}"
        raise ValueError(msg) from exc
    if not isinstance(obj, dict):
        # ValueError (not TypeError) so callers catch every malformed-frame case
        # with one `except ValueError`.
        msg = f"shell frame must be a JSON object, got {type(obj).__name__}"
        raise ValueError(msg)  # noqa: TRY004
    return obj
