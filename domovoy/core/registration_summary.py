""""Explain my app" — per-app registration summary after initialize().

After each successful ``initialize()`` the engine logs one compact multi-line
block per app describing what the app actually registered: listeners (entities
+ filters), schedules (with next fire time), webhooks, exposed MCP actions, and
servent entities. This surfaces "I subscribed to ``binary_sensor.hall`` instead
of ``binary_sensor.hallway``" at the moment that matters — right after
initialize/reload — without waiting for a callback to (not) fire.

The same data is available on demand from a running instance via
``domovoy explain <app>`` (``run_explain`` in ``domovoy/cli_ops.py``), which
renders it from GraphQL and adds ``times_called`` / ``last_error``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from domovoy.core.utils import get_callback_name

if TYPE_CHECKING:
    from domovoy.core.app_infra import AppWrapper


def _next_run_suffix(job_next_run: object) -> str:
    if job_next_run is None:
        return ""
    return f" -> next {job_next_run:%Y-%m-%d %H:%M:%S}"


def build_app_registration_summary(wrapper: AppWrapper) -> str:
    """Return the compact multi-line registration block for one app.

    Lines are ordered: schedules, listeners (state/event), webhooks, exposed
    actions, then servent entities. Returns a single-line "registered: nothing"
    when the app registered no callbacks, actions, or entities.
    """
    lines: list[str] = []

    for sched in wrapper.scheduler_callbacks.values():
        label = str(sched.trigger) if sched.trigger is not None else "schedule"
        next_run = ""
        if sched.job is not None:
            next_run = _next_run_suffix(getattr(sched.job, "next_run_time", None))
        lines.append(f"  [{label}] {get_callback_name(sched.callback)}{next_run}")
        if sched.description:
            lines.append(f"    filter: {sched.description}")

    for event_cb in wrapper.event_callbacks.values():
        label = ", ".join(event_cb.events) if event_cb.events else "event"
        lines.append(f"  [{label}] {get_callback_name(event_cb.callback)}")
        if event_cb.description:
            lines.append(f"    filter: {event_cb.description}")

    for webhook in wrapper.webhook_callbacks.values():
        methods = ",".join(webhook.allowed_methods)
        lines.append(f"  [webhook({webhook.webhook_path}) {methods}] {get_callback_name(webhook.callback)}")

    for mqtt_cb in wrapper.mqtt_callbacks.values():
        typed = f" into={mqtt_cb.body_type.__name__}" if mqtt_cb.body_type is not None else ""
        lines.append(f"  [mqtt({mqtt_cb.topic_filter}) qos={mqtt_cb.qos}{typed}] {get_callback_name(mqtt_cb.callback)}")

    lines.extend(f"  [action] {action_name}" for action_name in wrapper.app_actions)

    for entity in _list_servent_entities(wrapper):
        entity_id = entity.get("entity_id") or "pending"
        lines.append(f"  [entity:{entity.get('entity_type', '?')}] {entity.get('name', '?')} ({entity_id})")

    if not lines:
        return f"{wrapper.app_name} registered: nothing (no callbacks, actions, or entities)"

    header = f"{wrapper.app_name} registered:"
    return "\n".join([header, *lines])


def _list_servent_entities(wrapper: AppWrapper) -> list[dict[str, object]]:
    """Return the app's servent entity inventory, or [] when unavailable.

    Import is deferred to avoid a core -> plugins import cycle at module load.
    """
    try:
        from domovoy.plugins.servents import ServentsPlugin  # noqa: PLC0415

        plugin = wrapper.get_plugin(ServentsPlugin, "servents")
        if plugin is None:
            return []
        return plugin.list_entities()
    except Exception:  # the summary must never break app startup
        return []
