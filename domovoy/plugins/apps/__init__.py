"""Inter-app communication plugin.

Provides two mechanisms for apps to communicate without touching the Home
Assistant bus:

1. **Local event bus** — ``self.apps.emit(event, data)`` /
   ``self.callbacks.listen_app_event(event, callback)`` fires and receives
   engine-internal events that are invisible to HA listeners.  Events are
   published on a ``domovoy.local:`` namespace so they can never collide with
   HA event names, and they work correctly in HA-optional mode.

2. **App handles** — ``self.apps.get(name)`` returns the live ``AppBase``
   instance for a *RUNNING* app, or ``None`` when the target is unknown, not
   yet started, or has failed/terminated.  Handles are resolve-per-call —
   never cache the return value across ``await`` boundaries because a hot
   reload replaces the underlying instance.  Calling into a handle is
   equivalent to calling the target app's method directly from the caller's
   asyncio task; exceptions propagate to the *caller* and are **not**
   swallowed by the framework.

Lifetime contract:
    ``get()`` always queries the live engine registry, so a reference obtained
    before a hot reload becomes stale (the old ``AppBase`` instance is garbage
    collected once finalization completes).  The correct pattern is::

        async def on_event(self) -> None:
            alerts = self.apps.get("alerts_manager")
            if alerts is None:
                self.log.warning("alerts_manager is not running")
                return None
            await alerts.add_alert(...)   # type: ignore[union-attr]

    Do **not** do this::

        # BAD — caches the handle across reloads
        self._alerts = self.apps.get("alerts_manager")

Cross-app exception handling:
    Exceptions raised by the callee propagate to the caller unchanged.  The
    framework does *not* catch, log, or swallow them on your behalf.  Use a
    try/except in the caller or the normal ``listen_app_event`` path (which
    does have exception isolation via the callback instrumentation layer).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from domovoy.core.logging import get_logger
from domovoy.plugins.plugins import AppPlugin

if TYPE_CHECKING:
    from domovoy.applications import AppBase
    from domovoy.core.app_infra import AppWrapper
    from domovoy.core.services.callback_register import CallbackRegister

_logcore = get_logger(__name__)

# Reserved namespace prefix.  All local-bus events use this prefix so they can
# never collide with HA event names, even if HA ever introduces a conflicting
# naming scheme.  The colon is not valid in HA event names, guaranteeing
# separation.
_LOCAL_EVENT_PREFIX = "domovoy.local:"


def _local_event_name(event: str) -> str:
    """Return the fully-namespaced local-bus event key."""
    return f"{_LOCAL_EVENT_PREFIX}{event}"


class AppsPlugin(AppPlugin):
    """Plugin that exposes the local event bus and live app handle lookup.

    Injected as ``self.apps`` on every :class:`~domovoy.applications.AppBase`
    instance.
    """

    __register: CallbackRegister

    def __init__(
        self,
        name: str,
        wrapper: AppWrapper,
        register: CallbackRegister,
    ) -> None:
        super().__init__(name, wrapper)
        self.__register = register

    # ------------------------------------------------------------------
    # Local event bus
    # ------------------------------------------------------------------

    async def emit(self, event: str, data: dict[str, Any] | None = None) -> None:
        """Publish a local event on the engine-internal bus.

        The event is delivered to all listeners registered via
        :meth:`~domovoy.plugins.callbacks.CallbacksPlugin.listen_app_event`
        for the same *event* name.  It does **not** reach Home Assistant or
        any :meth:`~domovoy.plugins.callbacks.CallbacksPlugin.listen_event`
        listeners registered on the HA bus.

        Works correctly when Home Assistant is disabled.

        Args:
            event: An application-defined event name, e.g.
                ``"occupancy_changed"``.  Must not start with
                ``"domovoy.local:"`` — that prefix is applied internally.
            data: Optional payload dict.  Defaults to ``{}`` when omitted.

        Example::

            await self.apps.emit("occupancy_changed", {"room": "kitchen", "occupied": True})

        """
        if event.startswith(_LOCAL_EVENT_PREFIX):
            msg = (
                f"Local event name {event!r} must not start with the reserved"
                f" prefix {_LOCAL_EVENT_PREFIX!r}; the prefix is added internally."
            )
            raise ValueError(msg)

        namespaced = _local_event_name(event)
        payload: dict[str, Any] = data if data is not None else {}

        _logcore.trace(
            "App {app_name} emitting local event {event!r} -> {namespaced!r}",
            app_name=self._wrapper.app_name,
            event=event,
            namespaced=namespaced,
        )

        await self.__register.publish_event(namespaced, payload)

    # ------------------------------------------------------------------
    # App handle lookup
    # ------------------------------------------------------------------

    def get(self, app_name: str) -> AppBase[Any] | None:
        """Return the live instance of *app_name* if it is currently RUNNING.

        Returns ``None`` when the app is unknown, not yet started, in FAILED
        state, or has been terminated.  Resolve per use — do not cache the
        returned instance across ``await`` boundaries.

        Args:
            app_name: The unique name the target app was registered with.

        Returns:
            The live :class:`~domovoy.applications.AppBase` instance, or
            ``None``.

        Example::

            async def forward_alert(self, msg: str) -> None:
                alerts = self.apps.get("alerts_manager")
                if alerts is None:
                    self.log.warning("alerts_manager is not running; dropping alert")
                    return
                await alerts.add_alert(msg)  # type: ignore[union-attr]

        """
        # Lazy import avoids a package-level circular dependency: the engine
        # imports AppsPlugin during app construction; AppsPlugin importing
        # AppEngine at module level would introduce a cycle.
        from domovoy.core.engine.active_engine import get_active_engine  # noqa: PLC0415

        try:
            engine = get_active_engine()
        except Exception:
            _logcore.trace(
                "apps.get({app_name!r}) called before engine is ready; returning None",
                app_name=app_name,
            )
            return None

        running = engine.get_running_apps_by_name()
        app = running.get(app_name)

        if app is None:
            _logcore.trace(
                "apps.get({app_name!r}): app not RUNNING (not found in running registry)",
                app_name=app_name,
            )
        return app
