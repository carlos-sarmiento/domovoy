"""Curated REPL namespace for the attachable console.

Builds the ``dict`` of names visible in the console. The namespace is rebuilt on
every connection (and re-resolved per statement for app/entity lookups that must
reflect the live registry) so it never goes stale across hot reloads.
"""

from __future__ import annotations

import asyncio
import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from domovoy.core.engine.engine import AppEngine


def build_namespace(engine: AppEngine) -> dict[str, Any]:
    """Return the curated global namespace for a console session.

    Exposed names:

    - ``engine`` — the live :class:`AppEngine`.
    - ``apps`` — dict of app-name -> running ``AppBase`` instance (snapshot;
      call ``app(name)`` for an always-fresh lookup).
    - ``app(name)`` — fetch one running app instance by name (fresh each call).
    - ``hass`` — a running app's ``HassPlugin`` (``get_state``/``services``/…),
      or ``None`` when no app is running. ``hass.is_enabled()`` is ``False`` when
      HA is not configured.
    - ``entities`` — ``hass.entities`` typed accessor when the generated stubs
      provide it, else ``None``.
    - ``services`` — ``hass.services`` when HA is enabled, else ``None``.
    - ``states()`` — list every cached HA entity state (raw ``HassCore`` read).
    - ``get_state(entity_id)`` — cached HA state for one entity id (string or
      ``EntityID``), or ``None``.
    - ``asyncio`` / ``datetime`` — handy for ``await asyncio.sleep(...)`` etc.
    """
    hass_core = engine.get_hass_core()
    hass_plugin = engine.get_a_hass_plugin()

    def app(name: str) -> Any:  # noqa: ANN401 - returns a user AppBase of arbitrary type
        apps = engine.get_running_apps_by_name()
        if name not in apps:
            available = ", ".join(sorted(apps)) or "(none running)"
            msg = f"no running app named {name!r}. Running apps: {available}"
            raise KeyError(msg)
        return apps[name]

    def states() -> list[Any]:
        if hass_core is None:
            return []
        return hass_core.get_all_entities()

    def get_state(entity_id: Any) -> Any:  # noqa: ANN401 - accepts str or EntityID; returns typed state
        if hass_core is None:
            return None
        from domovoy.plugins.hass.domains import get_type_instance_for_entity_id  # noqa: PLC0415

        if isinstance(entity_id, str):
            entity_id = get_type_instance_for_entity_id(entity_id)
        return hass_core.get_state(entity_id)

    # ``entities`` / ``services`` are only meaningful through a live plugin.
    entities = getattr(hass_plugin, "entities", None) if hass_plugin is not None else None
    services = None
    if hass_plugin is not None and hass_plugin.is_enabled():
        services = getattr(hass_plugin, "services", None)

    return {
        "__name__": "__domovoy_shell__",
        "__builtins__": __builtins__,
        "engine": engine,
        "apps": engine.get_running_apps_by_name(),
        "app": app,
        "hass": hass_plugin,
        "hass_core": hass_core,
        "entities": entities,
        "services": services,
        "states": states,
        "get_state": get_state,
        "asyncio": asyncio,
        "datetime": datetime,
    }


def build_banner(engine: AppEngine) -> str:
    """Return the greeting banner shown once when a client connects."""
    apps = sorted(engine.get_running_apps_by_name())
    hass_core = engine.get_hass_core()
    if hass_core is None:
        hass_line = "hass: not configured"
    else:
        hass_line = "hass: connected" if hass_core.is_connected() else "hass: configured (disconnected)"

    app_line = f"apps ({len(apps)}): {', '.join(apps)}" if apps else "apps: none running"

    return (
        "Domovoy attachable console\n"
        "Runs in the engine's event loop. Top-level 'await' works.\n"
        "WARNING: a long-running or blocking statement STALLS the engine.\n"
        f"{hass_line}\n"
        f"{app_line}\n"
        "Names: engine, apps, app(name), hass, entities, services, "
        "states(), get_state(id), asyncio, datetime.\n"
        "Press Ctrl-D to disconnect."
    )
