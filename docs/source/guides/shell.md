# Attachable Async Console (`domovoy shell`)

`domovoy shell` attaches an interactive Python REPL to a **running** Domovoy
engine. It evaluates statements — including top-level `await` — inside the
engine's own event loop, with your apps, Home Assistant state, and services in
scope. Use it to prototype an automation interactively before writing an app:

```python
>>> await hass.get_state(entities.light.porch)
>>> app("motion_lights").config
>>> await hass.services.light.turn_on(entity_id=entities.light.porch, brightness=180)
```

The console is **opt-in and disabled by default**. It must be explicitly enabled
in `config.yml`.

## Enabling it

```yaml
shell:
  enabled: true # default: false
  socket_path: /var/lib/domovoy/domovoy-shell.sock # default
```

Both the engine (server) and the client read `shell.socket_path` from the same
config, so once enabled you can attach with no extra flags:

```bash
# In one terminal: run the engine (with shell.enabled: true)
domovoy run -c config.yml

# In another terminal: attach the console
domovoy shell -c config.yml

# Or point directly at the socket, bypassing config discovery
domovoy shell --socket /var/lib/domovoy/domovoy-shell.sock
```

Press **Ctrl-D** at the prompt to disconnect cleanly. **Ctrl-C** abandons the
current (possibly multi-line) statement and returns you to a fresh prompt.

## What's in scope

The REPL namespace is curated and rebuilt for each connection:

| Name            | Description                                                                      |
| --------------- | -------------------------------------------------------------------------------- |
| `engine`        | The live `AppEngine`.                                                            |
| `apps`          | Dict of app-name → running `AppBase` instance (snapshot at connect time).        |
| `app(name)`     | Fetch one running app instance by name — re-resolved live on each call.          |
| `hass`          | A running app's `HassPlugin` (`get_state`, `services`, …), or `None`.            |
| `hass_core`     | The engine's raw `HassCore` (state cache), or `None` when HA is not configured.  |
| `entities`      | `hass.entities` typed accessor when the generated stubs provide it, else `None`. |
| `services`      | `hass.services` when HA is enabled, else `None`.                                 |
| `states()`      | List every cached HA entity state.                                               |
| `get_state(id)` | Cached HA state for one entity id (string or `EntityID`), or `None`.             |
| `asyncio`       | For `await asyncio.sleep(...)` and friends.                                      |
| `datetime`      | The `datetime` module.                                                           |

Assignments persist across statements within a session, so you can build up
state (`nums = [...]`, then `sum(nums)`) as in any REPL. Statement completeness
is decided by the engine, so multi-line blocks (`def`, `for`, `async def`) work
naturally — keep typing until the block closes.

## Security model

The console runs **arbitrary Python inside your engine process**. There is no
sandbox, and none is attempted — the goal is a developer debug console, not a
multi-tenant service. The safety boundary is entirely the filesystem:

- The server listens on a **UNIX domain socket, never TCP.** A TCP listener
  would expose code execution to the network with no owner-scoped guarantee; a
  filesystem socket does not.
- The socket file is created with mode **`0600`** (owner read/write only). On a
  UNIX system the OS enforces that only the process owner (and root) can
  `connect()`. **That permission is the authentication.** Anyone who can open the
  socket already has the privileges of the user running Domovoy and could attach
  a debugger or edit your app files anyway — so a bearer token would add no real
  boundary while implying a false one. None is used.
- The socket is created just before it starts accepting connections and is
  **removed when the engine stops.** On startup, a leftover socket from a prior
  unclean shutdown is treated as stale and unlinked; a pre-existing path that is
  **not** a socket (a regular file, directory, or symlink) is **refused** rather
  than deleted, so the console can never destroy unrelated data.

Keep the socket on a directory only your Domovoy user can reach (the default
`/var/lib/domovoy/` in the hardened container already is). Do not place it on a
world-writable path such as a shared `/tmp` on a multi-user host.

## Concurrency caveat

Statements execute **on the engine's event loop.** A long-running or blocking
statement (a `time.sleep`, a tight loop, a slow synchronous call) **stalls the
whole engine** — callbacks, scheduling, and HA I/O — until it returns. This is
inherent to an in-process REPL and is acceptable for a manual debug tool, but it
means the console is not the place to run heavy computation. Prefer `await` on
coroutines (which yield back to the loop) and keep statements quick. The client
banner repeats this warning on every connect.

## How it works

- **Server** (`domovoy/core/services/shell/server.py`): an engine service,
  constructed only when `shell.enabled` is true and started after apps/HA come
  up (so the first session sees a live namespace). A bind failure is logged and
  the console is disabled — it never prevents the engine from running apps.
- **Interpreter** (`.../shell/interpreter.py`): compiles source with
  `PyCF_ALLOW_TOP_LEVEL_AWAIT`; a coroutine code object is awaited on the loop.
  A trailing expression is echoed like the standard REPL. Every exception from
  evaluated code is caught and returned to the client as a traceback string — it
  never crashes the engine.
- **Protocol** (`.../shell/protocol.py`): newline-delimited JSON frames. The
  client is a thin pipe; the engine decides statement completeness and returns
  `ok` / `error` / `incomplete` per statement.
- **Client** (`domovoy/shell_client.py`): line-oriented REPL that ships the
  accumulated source and prints whatever comes back.

Key source files:

- `domovoy/core/services/shell/` — server, interpreter, namespace, protocol
- `domovoy/shell_client.py` — the `domovoy shell` client
- `domovoy/core/configuration.py` — `ShellConfig` dataclass
- `domovoy/core/engine/engine.py` — service construction + lifecycle wiring
- `tests/test_shell.py` — full test suite
