"""Actionable mobile notification helper.

Usage::

    notifier = self.hass.notify("mobile_app_carlos_phone")

    # Fire-and-forget
    await notifier.send("Doorbell rang", title="Front door", tag="doorbell")

    # Awaitable — blocks until the user taps an action or the timeout elapses
    choice = await notifier.ask(
        "Garage left open for 10 minutes",
        actions=["Close it", "Ignore"],
        timeout=Interval(minutes=5),
    )
    if choice == "Close it":
        await self.hass.services.cover.close_cover(entity_id=garage)

Pure convenience layer over :meth:`~domovoy.plugins.hass.HassPlugin.call_service`
and :meth:`~domovoy.plugins.callbacks.CallbacksPlugin.listen_typed_event`.  No
new transport, no new event plumbing — correlates by unique action-id prefix so
concurrent asks never cross-talk.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import TYPE_CHECKING, Any

from domovoy.applications.types import Interval
from domovoy.plugins.hass.events import MobileAppNotificationAction

if TYPE_CHECKING:
    from domovoy.plugins.callbacks import CallbacksPlugin
    from domovoy.plugins.hass import HassPlugin

# Sentinel returned by ask() when the timeout elapses before any action is tapped.
_TIMED_OUT: object = object()


class MobileNotifier:
    """Typed helper for sending mobile notifications through a specific HA notify service.

    Obtain one via ``self.hass.notify(service_suffix)``; a new instance is
    created on every call so there is no shared mutable state across usages.

    Args:
        hass: The :class:`~domovoy.plugins.hass.HassPlugin` used to call HA services.
        callbacks: The :class:`~domovoy.plugins.callbacks.CallbacksPlugin` used to
            listen for the response event.
        service_name: Full notify service name in ``domain.service`` form, e.g.
            ``"notify.mobile_app_carlos_phone"``.  ``HassPlugin.notify()`` handles
            normalisation: if the caller passes only the suffix (``"mobile_app_carlos_phone"``)
            it is prefixed with ``"notify."``.

    """

    def __init__(
        self,
        hass: HassPlugin,
        callbacks: CallbacksPlugin,
        service_name: str,
    ) -> None:
        self._hass = hass
        self._callbacks = callbacks
        self._service_name = service_name

    # ------------------------------------------------------------------
    # Fire-and-forget
    # ------------------------------------------------------------------

    async def send(
        self,
        message: str,
        *,
        title: str | None = None,
        tag: str | None = None,
        image: str | None = None,
        critical: bool = False,
        **extra: Any,  # noqa: ANN401
    ) -> None:
        """Send a simple push notification with no response expected.

        Args:
            message: Notification body text.
            title: Optional notification title.
            tag: Optional tag for notification grouping/replacement.  On iOS the
                tag is ``"tag"``; the same value is sent for both platforms.
            image: Optional image URL (e.g. ``"/api/camera_proxy/camera.door"``).
            critical: When ``True``, sets ``push.sound.critical: 1`` (iOS) and
                ``ttl: 0`` + ``priority: high`` (Android).
            **extra: Any additional kwargs are merged into the notification ``data``
                dict and forwarded to HA as-is.

        """
        data: dict[str, Any] = dict(extra)
        if tag is not None:
            data["tag"] = tag
        if image is not None:
            data["image"] = image
        if critical:
            # iOS critical alert (volume override, bypasses silent mode)
            data.setdefault("push", {})
            data["push"].setdefault("sound", {})
            data["push"]["sound"]["critical"] = 1
            data["push"]["sound"].setdefault("name", "default")
            # Android high-priority / TTL-0 for critical
            data.setdefault("ttl", 0)
            data.setdefault("priority", "high")

        service_data: dict[str, Any] = {"message": message}
        if title is not None:
            service_data["title"] = title
        if data:
            service_data["data"] = data

        await self._hass.call_service(self._service_name, **service_data)  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # Awaitable ask
    # ------------------------------------------------------------------

    async def ask(
        self,
        message: str,
        *,
        actions: list[str],
        title: str | None = None,
        tag: str | None = None,
        timeout: Interval | None = None,  # noqa: ASYNC109
        **extra: Any,  # noqa: ANN401
    ) -> str | None:
        """Send an actionable notification and await the user's choice.

        Generates a unique correlation prefix, wires up a
        ``mobile_app_notification_action`` listener that filters to only
        matching action-IDs (so concurrent ``ask`` calls never interfere), then
        fires the notify service call.

        Cleans up the event listener on answer, timeout, or task cancellation
        (via ``try/finally``).

        Args:
            message: Notification body text.
            actions: Human-readable button labels.  Each label is sent as both
                the ``action`` identifier and the ``title`` shown to the user;
                the returned value is the exact label string the user tapped.
                Labels are normalised to upper-snake-case internally so HA
                accepts them (``"Close it"`` → ``"CLOSE_IT"``).  The raw label
                (not the internal ID) is what the caller receives.
            title: Optional notification title.
            tag: Optional tag for notification grouping/replacement.
            timeout: Optional duration to wait for a response.  ``None`` waits
                indefinitely.  When the timeout elapses ``None`` is returned
                (not an exception).
            **extra: Additional kwargs merged into the notification ``data`` dict.

        Returns:
            The label string the user tapped, or ``None`` if the timeout elapsed
            before any action was received.

        Raises:
            ValueError: If ``actions`` is empty.

        """
        if not actions:
            msg = "ask() requires at least one action"
            raise ValueError(msg)

        # --- Build per-ask unique correlation prefix ---
        correlation_id = uuid.uuid4().hex

        # Map internal action-ID → original label for the return value
        action_id_to_label: dict[str, str] = {}
        ha_actions: list[dict[str, str]] = []
        for label in actions:
            # HA expects the action identifier to be upper-snake-case; titles can be anything.
            action_id = f"DOMOVOY_{correlation_id}_{_to_action_id(label)}"
            action_id_to_label[action_id] = label
            ha_actions.append({"action": action_id, "title": label})

        # --- Future that resolves when the user taps an action ---
        future: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()

        listener_id: str | None = None
        try:
            # --- Register event listener BEFORE sending the notification ---
            def _on_action(ev: MobileAppNotificationAction) -> None:
                if ev.action in action_id_to_label and not future.done():
                    future.set_result(action_id_to_label[ev.action])

            listener_id = self._callbacks.listen_typed_event(
                MobileAppNotificationAction,
                _on_action,
                oneshot=False,  # we cancel manually after the first match
            )

            # --- Send the notification ---
            data: dict[str, Any] = dict(extra)
            if tag is not None:
                data["tag"] = tag
            data["actions"] = ha_actions

            service_data: dict[str, Any] = {"message": message}
            if title is not None:
                service_data["title"] = title
            service_data["data"] = data

            await self._hass.call_service(self._service_name, **service_data)  # type: ignore[arg-type]

            # --- Await the response ---
            if timeout is None:
                return await future

            try:
                async with asyncio.timeout(timeout.total_seconds()):
                    return await future
            except TimeoutError:
                return None

        finally:
            if listener_id is not None:
                self._callbacks.cancel_callback(listener_id)


def _to_action_id(label: str) -> str:
    """Normalise a human-readable label to an upper-snake-case action identifier.

    Examples::

        "Close it"  → "CLOSE_IT"
        "Ignore"    → "IGNORE"
        "Say hello" → "SAY_HELLO"

    Only ASCII alphanumerics are kept; everything else becomes an underscore.
    Consecutive underscores are collapsed to one.
    """
    result = "".join(ch if ch.isalnum() else "_" for ch in label.upper())
    # Collapse runs of underscores
    while "__" in result:
        result = result.replace("__", "_")
    return result.strip("_") or "ACTION"
