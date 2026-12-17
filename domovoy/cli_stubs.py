"""First-class type-stub bootstrap.

``domovoy stubs [-c config.yml] [--out DIR]`` connects to Home Assistant via a
short-lived WebSocket session, fetches all entity states and service definitions,
then generates the ``entities.pyi`` and ``services.pyi`` synthetic stub files into
``--out`` (default: ``./typings/domovoy_typing``).

The module is intentionally kept import-light: heavy HA/typing imports happen
inside the async functions so ``domovoy --help`` stays fast.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any


class StubsResult:
    """Result of a ``domovoy stubs generate`` run."""

    def __init__(
        self,
        *,
        ok: bool,
        error: str | None = None,
        hint: str | None = None,
        entities_path: str | None = None,
        services_path: str | None = None,
        entity_count: int = 0,
        domain_count: int = 0,
        service_count: int = 0,
        service_domain_count: int = 0,
    ) -> None:
        self.ok = ok
        self.error = error
        self.hint = hint
        self.entities_path = entities_path
        self.services_path = services_path
        self.entity_count = entity_count
        self.domain_count = domain_count
        self.service_count = service_count
        self.service_domain_count = service_domain_count


class _FetchError(Exception):
    """Carries a human-readable error + optional hint from _connect_and_fetch."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


async def _connect_and_fetch(
    hass_url: str,
    hass_access_token: str,
    *,
    connect_timeout: float = 10.0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Connect to HA WebSocket, authenticate, fetch states + services.

    Returns ``(states, services)`` on success.  Raises :class:`_FetchError` on
    any failure (unreachable HA, bad token, protocol error, timeout).
    """
    uri = f"{hass_url.rstrip('/')}/api/websocket"

    try:
        from websockets.asyncio.client import connect  # noqa: PLC0415
    except ImportError as exc:
        raise _FetchError("websockets package not available (required for HA connectivity)") from exc

    # --- Open WebSocket ---
    try:
        async with asyncio.timeout(connect_timeout):
            ws = await connect(uri, max_size=32 * 1024 * 1024)
    except TimeoutError as exc:
        raise _FetchError(
            f"Timed out connecting to HA WebSocket at {uri!r} after {connect_timeout:.0f}s.",
            hint="Check that hass_url in config.yml is correct and HA is running.",
        ) from exc
    except Exception as exc:
        raise _FetchError(
            f"Cannot reach HA WebSocket at {uri!r}: {type(exc).__name__}: {exc}",
            hint="Check that hass_url in config.yml is correct and HA is running.",
        ) from exc

    # --- Auth handshake ---
    try:
        async with asyncio.timeout(connect_timeout):
            raw = await ws.recv()
            msg = json.loads(raw) if isinstance(raw, (str, bytes)) else raw

            if msg.get("type") != "auth_required":
                await ws.close()
                raise _FetchError(
                    f"HA sent unexpected first message type {msg.get('type')!r} (expected auth_required).",
                    hint="Is the URL pointing to a Home Assistant WebSocket API?",
                )

            await ws.send(json.dumps({"type": "auth", "access_token": hass_access_token}))
            raw = await ws.recv()
            auth_msg = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except _FetchError:
        raise
    except TimeoutError as exc:
        with contextlib.suppress(Exception):
            await ws.close()
        raise _FetchError("HA auth handshake timed out. HA is reachable but did not respond in time.") from exc
    except Exception as exc:
        with contextlib.suppress(Exception):
            await ws.close()
        raise _FetchError(f"Error during HA auth handshake: {type(exc).__name__}: {exc}") from exc

    if auth_msg.get("type") != "auth_ok":
        with contextlib.suppress(Exception):
            await ws.close()
        raise _FetchError(
            "Home Assistant rejected the access token.",
            hint=(
                "Check that hass_access_token in config.yml is a valid long-lived access token. "
                "Generate one in HA under Profile → Long-Lived Access Tokens."
            ),
        )

    # --- Fetch states ---
    try:
        async with asyncio.timeout(connect_timeout):
            await ws.send(json.dumps({"id": 1, "type": "get_states"}))
            raw = await ws.recv()
            resp = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            if not resp.get("success"):
                err_msg = resp.get("error", {}).get("message", "unknown error")
                raise _FetchError(f"get_states failed: {err_msg}")
            states: list[dict[str, Any]] = resp.get("result") or []
    except _FetchError:
        with contextlib.suppress(Exception):
            await ws.close()
        raise
    except TimeoutError as exc:
        with contextlib.suppress(Exception):
            await ws.close()
        raise _FetchError("Timed out waiting for get_states response from HA.") from exc
    except Exception as exc:
        with contextlib.suppress(Exception):
            await ws.close()
        raise _FetchError(f"Error fetching entity states: {type(exc).__name__}: {exc}") from exc

    # --- Fetch services ---
    try:
        async with asyncio.timeout(connect_timeout):
            await ws.send(json.dumps({"id": 2, "type": "get_services"}))
            raw = await ws.recv()
            resp = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            if not resp.get("success"):
                err_msg = resp.get("error", {}).get("message", "unknown error")
                raise _FetchError(f"get_services failed: {err_msg}")
            services: dict[str, Any] = resp.get("result") or {}
    except _FetchError:
        with contextlib.suppress(Exception):
            await ws.close()
        raise
    except TimeoutError as exc:
        with contextlib.suppress(Exception):
            await ws.close()
        raise _FetchError("Timed out waiting for get_services response from HA.") from exc
    except Exception as exc:
        with contextlib.suppress(Exception):
            await ws.close()
        raise _FetchError(f"Error fetching service definitions: {type(exc).__name__}: {exc}") from exc

    with contextlib.suppress(Exception):
        await ws.close()

    return states, services


def _process_entity_states(
    states: list[dict[str, Any]],
) -> tuple[dict[str, set[str]], dict[str, tuple[str, list[str] | None]], dict[str, list[str]]]:
    """Convert raw HA state dicts into stub generator input format.

    Returns ``(domains, sensor_info, select_info)`` — the exact arguments
    consumed by ``generate_stub_file_for_synthetic_entities``.
    """
    domains: dict[str, set[str]] = {}
    sensor_info: dict[str, tuple[str, list[str] | None]] = {}
    select_info: dict[str, list[str]] = {}

    for state in states:
        entity_id_str: str = state.get("entity_id", "")
        if "." not in entity_id_str:
            continue
        domain, entity_name = entity_id_str.split(".", 1)

        if domain not in domains:
            domains[domain] = set()
        domains[domain].add(entity_name)

        attributes: dict[str, Any] = state.get("attributes", {}) or {}

        if domain == "sensor":
            device_class = attributes.get("device_class")
            state_class = attributes.get("state_class")
            options: list[str] | None = None

            if device_class is None and state_class is not None:
                device_class = "domovoy_number"

            if device_class == "enum":
                raw_options = attributes.get("options", [])
                options = [str(x) for x in raw_options] if raw_options else []

            sensor_info[entity_name] = (str(device_class) if device_class is not None else "None", options)

        elif domain == "select":
            raw_options = attributes.get("options", [])
            select_info[entity_name] = [str(x) for x in raw_options] if raw_options else []

    return domains, sensor_info, select_info


async def generate_stubs(
    config_path: str | None,
    out_dir: str,
    *,
    connect_timeout: float = 10.0,
) -> StubsResult:
    """Generate entity and service stubs from a live HA instance.

    :param config_path: Path to ``config.yml``. Required to discover ``hass_url``
        and ``hass_access_token``.
    :param out_dir: Directory to write ``entities.pyi`` and ``services.pyi``.
    :param connect_timeout: WebSocket timeout in seconds.
    :returns: :class:`StubsResult` describing what was generated.
    """
    if config_path is None:
        return StubsResult(
            ok=False,
            error="No config file specified.",
            hint="Pass -c config.yml to specify your configuration file.",
        )

    # Read config file synchronously (acceptable in a CLI command before the async work begins).
    cfg_path = Path(config_path)
    try:
        config_text = await asyncio.to_thread(cfg_path.read_text)  # type: ignore[arg-type]
    except OSError as exc:
        return StubsResult(
            ok=False,
            error=f"Cannot read config file {config_path!r}: {exc}",
            hint="Check the path and file permissions.",
        )

    # Load config (sets global get_main_config() so stub generators can call it).
    # Suppress if already set (e.g. during tests that share process state).
    from domovoy.core.config_errors import ConfigDiagnosticError  # noqa: PLC0415

    try:
        from domovoy.core.configuration import load_main_config_from_yaml  # noqa: PLC0415

        load_main_config_from_yaml(config_text, config_path)
    except ConfigDiagnosticError as exc:
        return StubsResult(
            ok=False,
            error=f"Config error in {config_path!r}",
            hint=exc.render(),
        )
    except Exception:
        # Config already loaded (test isolation / multiple CLI calls in same process).
        pass

    from domovoy.core.configuration import get_main_config  # noqa: PLC0415

    try:
        main_config = get_main_config()
    except Exception as exc:
        return StubsResult(
            ok=False,
            error=f"Failed to load configuration: {exc}",
        )

    hass_url: str | None = main_config.hass_url
    hass_access_token: str | None = main_config.hass_access_token

    if not hass_url or not hass_access_token:
        return StubsResult(
            ok=False,
            error="Home Assistant is not configured (hass_url or hass_access_token missing).",
            hint=(
                "Add hass_url and hass_access_token to config.yml. "
                "Without a live HA connection, stubs cannot be generated."
            ),
        )

    # --- Connect to HA and fetch data ---
    try:
        states, services = await _connect_and_fetch(
            hass_url,
            hass_access_token,
            connect_timeout=connect_timeout,
        )
    except _FetchError as exc:
        return StubsResult(ok=False, error=str(exc), hint=exc.hint)

    # --- Process and write stubs ---
    out_path = Path(out_dir)

    domains, sensor_info, select_info = _process_entity_states(states)

    entity_count = sum(len(e) for e in domains.values())
    domain_count = len(domains)
    service_count = sum(len(sv) for sv in services.values())
    service_domain_count = len(services)

    entities_path = out_path / "entities.pyi"
    services_path = out_path / "services.pyi"

    from domovoy.plugins.hass.typing.entities import (  # noqa: PLC0415
        generate_stub_file_for_synthetic_entities,
    )
    from domovoy.plugins.hass.typing.services import (  # noqa: PLC0415
        generate_stub_file_for_synthetic_services,
    )

    try:
        await asyncio.to_thread(out_path.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(
            generate_stub_file_for_synthetic_entities,
            domains,
            str(entities_path),
            sensor_info,
            select_info,
        )
        await asyncio.to_thread(
            generate_stub_file_for_synthetic_services,
            services,
            str(services_path),
        )
    except OSError as exc:
        return StubsResult(
            ok=False,
            error=f"Failed to write stub files to {out_dir!r}: {exc}",
            hint="Check that the output directory is writable.",
        )
    except Exception as exc:
        return StubsResult(
            ok=False,
            error=f"Stub generation failed: {type(exc).__name__}: {exc}",
        )

    return StubsResult(
        ok=True,
        entities_path=str(entities_path),
        services_path=str(services_path),
        entity_count=entity_count,
        domain_count=domain_count,
        service_count=service_count,
        service_domain_count=service_domain_count,
    )


def run_stubs(
    config_path: str,
    out_dir: str,
    *,
    connect_timeout: float = 10.0,
) -> int:
    """Entry point called from ``domovoy/cli.py`` for the ``stubs`` subcommand.

    Runs the async generation and prints a human-readable report.  Returns the
    process exit code (0 = success, 1 = failure).
    """
    import sys  # noqa: PLC0415

    result = asyncio.run(
        generate_stubs(config_path, out_dir, connect_timeout=connect_timeout),
    )

    if not result.ok:
        print(f"Error: {result.error}", file=sys.stderr)
        if result.hint:
            print(f"\n{result.hint}", file=sys.stderr)
        return 1

    if result.entities_path is None or result.services_path is None:
        print("Error: stub paths not set (internal error)", file=sys.stderr)
        return 1

    print(
        f"Generated stubs from Home Assistant:\n"
        f"  Entities : {result.entity_count} entities across {result.domain_count} domains\n"
        f"  Services : {result.service_count} services across {result.service_domain_count} domains\n"
        f"\n"
        f"  entities.pyi -> {result.entities_path}\n"
        f"  services.pyi -> {result.services_path}\n",
    )
    print(
        "Add this to your pyproject.toml to enable IDE type checking:\n\n"
        "  [tool.pyright]\n"
        f'  stubPath = "{Path(result.entities_path).parent.parent}"\n',
    )
    return 0
