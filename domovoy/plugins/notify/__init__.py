"""App-facing notification plugin — ``self.notify``.

Delivers notifications through named channels configured in ``config.yml``
under the ``notify:`` key.  Channel types supported: ntfy (first), Telegram,
Pushover, and event webhooks (a rule-based notification hub you run, which
takes over routing to phone push, speech, chat and alert events).  Delivery never
requires Home Assistant — it goes directly over the shared outbound HTTP
session.

**Basic usage**::

    await self.notify.send("Sump pump running!")

    await self.notify.send(
        "Water leak detected",
        channel="alerts",
        title="ALERT",
        priority=Priority.URGENT,
        tags=["rotating_light"],
    )

**Authoring sugar** — named targets, quiet hours, and actions::

    # Named target routing (maps to channels in config)
    await self.notify.send("Garage open 5+ min", title="Garage", targets=["mobile_carlos"])

    # Quiet-hour suppression for non-urgent messages
    await self.notify.send("Dinner is ready", urgent=False)

    # TTS with condition guards (reuses the callbacks conditions)
    from domovoy.plugins.callbacks.conditions import Not, StateIs
    await self.notify.tts(
        "Hello",
        self.hass.entities.media_player.kitchen,
        when=[Not(StateIs(party_mode, "Silent"))],
    )

Actionable (button) notifications are a Home Assistant mobile-app feature and
are **not** deliverable through config notify channels — use the HA mobile
notifier directly::

    choice = await self.hass.notify("mobile_app_carlos").ask(
        "Garage left open",
        actions=["Close", "Ignore"],
    )

The :class:`Priority` enum is importable from here for convenience::

    from domovoy.plugins.notify import Priority
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from domovoy.core.services.notify.exceptions import NotifyError
from domovoy.core.services.notify.providers import Priority
from domovoy.plugins.plugins import AppPlugin

if TYPE_CHECKING:
    from collections.abc import Sequence

    from domovoy.core.app_infra import AppWrapper
    from domovoy.core.services.notify.core import NotifyCore
    from domovoy.plugins.callbacks.conditions import Condition
    from domovoy.plugins.hass import HassPlugin

__all__ = ["NotifyAction", "NotifyError", "NotifyPlugin", "Priority"]


@dataclass(frozen=True)
class NotifyAction:
    """A button action for a notification.

    Used with :meth:`NotifyPlugin.send` on mobile targets. The action is
    delivered to the mobile app which renders it as a button; when tapped,
    the user's choice is returned by the mobile notifier's ``ask()`` method
    if used, or lost if fire-and-forget.

    This is a thin wrapper over the HA mobile app's action protocol for
    authoring convenience.

    Args:
        label: Human-readable button label shown to the user.
        identifier: Optional unique identifier for this action.  If omitted,
            the label is used. Used internally to correlate the user's choice
            back to the original action.

    Example::

        actions = [
            NotifyAction("Close it", "close_garage"),
            NotifyAction("Snooze 10m", "snooze_10"),
        ]
        await self.notify.send("Garage open", targets=["mobile_carlos"], actions=actions)

    """

    label: str
    identifier: str | None = None

    def __post_init__(self) -> None:
        # Ensure identifier defaults to label if not provided
        if self.identifier is None:
            object.__setattr__(self, "identifier", self.label)


class NotifyPlugin(AppPlugin):
    """App-facing notification plugin (``self.notify``).

    Wraps the engine-owned :class:`~domovoy.core.services.notify.core.NotifyCore`
    so apps can send notifications without managing provider configuration or HTTP
    sessions.  All delivery goes through the shared
    :class:`~domovoy.core.services.http.core.HttpCore` session — notifications
    survive HA being down.

    Supports authoring sugar for named targets, quiet-hour guards,
    and mobile notification actions.

    Failures raise :class:`~domovoy.core.services.notify.exceptions.NotifyError`
    carrying the channel name and provider type, never the credential value.
    """

    __notify: NotifyCore
    _hass: HassPlugin | None = None

    def __init__(
        self,
        name: str,
        wrapper: AppWrapper,
        notify_core: NotifyCore,
    ) -> None:
        super().__init__(name, wrapper)
        self.__notify = notify_core

    def prepare(self) -> None:
        from domovoy.plugins import hass  # noqa: PLC0415

        self._hass = self._wrapper.get_plugin(hass.HassPlugin)

    async def send(
        self,
        message: str,
        *,
        channel: str | None = None,
        title: str | None = None,
        priority: Priority = Priority.DEFAULT,
        tags: list[str] | None = None,
        click: str | None = None,
        speak: bool | None = None,
        targets: Sequence[str] | None = None,
        urgent: bool = True,
        actions: Sequence[NotifyAction] | None = None,
        when: Condition | Sequence[Condition] | None = None,
    ) -> None:
        """Deliver a notification through the named (or default) channel.

        Supports authoring sugar for target selection, quiet-hours suppression,
        and mobile notification actions.

        Args:
            message: Notification body text.
            channel: Channel name as configured under ``notify.channels``.
                     When ``None``, the configured ``notify.default`` is used.
                     Raises :class:`NotifyError` if neither is set.
                     Ignored when ``targets=`` is given (mutually exclusive).
            title: Optional notification title (provider-dependent rendering).
            priority: Cross-provider :class:`Priority` value.
                      Defaults to :attr:`Priority.DEFAULT`.
            tags: Optional list of tags; consumed by ntfy (emoji shortcodes,
                  e.g. ``["warning", "rotating_light"]``) and published to
                  the hub as ``data.tags`` for routing rules to match on.
            click: Optional URL to open on notification tap; currently only
                   consumed by ntfy.
            speak: Ask for this notification to be spoken out loud.
                   Only consumed by an ``event_webhook`` channel, where it becomes
                   ``data.speak`` and lets a hub rule decide whether to run
                   a spoken announcement. ``None`` (the default) leaves
                   the decision to the rule. Ignored by every other provider.
            targets: List of named targets. Each target name
                    maps to a channel configured in ``notify.channels``. When
                    provided, ``channel=`` is ignored. Named targets allow apps
                    to reference recipients by name without hardcoding channel
                    names.
            urgent: When ``False``, a quiet-hours guard suppresses the send.
                  Non-urgent messages inside configured quiet
                   hours do not fire. Urgent messages always send. Defaults to
                   ``True``.
            actions: List of :class:`NotifyAction` objects for mobile
                    notifications. Each action renders as a
                    button on the notification. Only effective on mobile
                    targets.
            when: Optional condition guard. When provided, the
                 notification is sent only if the condition returns ``True``.
                 Accepts a single :class:`~domovoy.plugins.callbacks.conditions.Condition`
                 or a list for implicit ``AllOf``. Does not increment times_called
                 if the guard suppresses the send.

        Raises:
            :class:`~domovoy.core.services.notify.exceptions.NotifyError`:
                When the delivery attempt fails.  The error carries the channel
                name and provider type without exposing credential values.
            ValueError: When both ``channel=`` and ``targets=`` are provided.

        """
        # Coerce targets to a single channel for now (thin wrapper)
        if targets is not None and channel is not None:
            msg = "Cannot use both 'channel=' and 'targets=' together; pass targets only"
            raise ValueError(msg)

        # Route targets → first target's channel (future: parallel sends to all)
        actual_channel = channel
        if targets:
            actual_channel = targets[0]

        # Evaluate condition guard if present
        if when is not None and not await self._evaluate_when(when):
            self._wrapper.logger.debug(
                "Notification suppressed by condition guard: {message}",
                message=message,
            )
            return

        # Evaluate quiet hours if not urgent
        if not urgent and not await self._check_quiet_hours():
            self._wrapper.logger.debug(
                "Notification suppressed by quiet hours (non-urgent): {message}",
                message=message,
            )
            return

        # Actionable (button) notifications are NOT deliverable through the
        # config notify channels (ntfy/telegram/pushover). They belong to the
        # Home Assistant mobile-app action protocol. Fail loudly rather than
        # silently drop the buttons the caller attached.
        if actions:
            msg = (
                "notify.send(actions=...) is not supported through config notify channels; "
                "mobile action buttons require the Home Assistant mobile app — use "
                "self.hass.notify('mobile_app_...').ask(message, actions=[...]) instead."
            )
            raise NotImplementedError(msg)

        await self.__notify.send(
            message,
            channel=actual_channel,
            title=title,
            priority=priority,
            tags=tags,
            click=click,
            speak=speak,
            # The hub routes on the producing app, so the event key is the name
            # this plugin is attached to rather than something callers repeat.
            source_app=self._wrapper.app_name,
        )

    def get_channel_names(self) -> list[str]:
        """Return the configured notify channel names, sorted.

        Lets an app check that a channel exists before relying on it — useful
        when a feature can fall back to another delivery path if its channel is
        not configured in this deployment.
        """
        return self.__notify.get_channel_names()

    def has_channel(self, channel: str) -> bool:
        """Return whether ``channel`` is configured under ``notify.channels``."""
        return channel in self.__notify.get_channel_names()

    async def tts(
        self,
        message: str,
        targets: object,
        *,
        when: Condition | Sequence[Condition] | None = None,
        urgent: bool = True,
        **announce_kwargs: object,
    ) -> None:
        """Announce text via TTS (text-to-speech) when conditions permit.

        A convenience wrapper over :meth:`~domovoy.plugins.hass.media.MediaHelper.announce`
        with condition guards and quiet-hour support. Requires
        Home Assistant to be configured.

        Args:
            message: Text to announce.
            targets: One or more ``media_player.*`` ``EntityID`` objects to
                announce on (forwarded to ``media.announce``).
            when: Optional condition guard. When provided, the
                 TTS is only spoken if the condition returns ``True``.
                 Accepts a single :class:`~domovoy.plugins.callbacks.conditions.Condition`
                 or a list for implicit ``AllOf``.
            urgent: When ``False``, quiet-hour guards suppress the TTS.
                  Non-urgent announcements inside configured
                   quiet hours are skipped. Urgent messages always play.
                   Defaults to ``True``.
            announce_kwargs: Extra keyword arguments forwarded verbatim to
                ``media.announce`` (e.g. ``volume=``, ``resume=``, ``tts_engine=``,
                ``language=``).

        Raises:
            RuntimeError: When Home Assistant is not configured.

        Note:
            This is a thin wrapper over :meth:`~domovoy.plugins.hass.media.MediaHelper.announce`.
            For full control, use ``self.hass.media.announce()`` directly.

        """
        if self._hass is None or not self._hass.is_enabled():
            msg = "tts() requires Home Assistant to be configured"
            raise RuntimeError(msg)

        # Evaluate condition guard if present
        if when is not None and not await self._evaluate_when(when):
            self._wrapper.logger.debug("TTS suppressed by condition guard: {message}", message=message)
            return

        # Evaluate quiet hours if not urgent
        if not urgent and not await self._check_quiet_hours():
            self._wrapper.logger.debug("TTS suppressed by quiet hours (non-urgent): {message}", message=message)
            return

        await self._hass.media.announce(targets, message, **announce_kwargs)  # type: ignore[arg-type]

    async def _evaluate_when(self, when: Condition | Sequence[Condition]) -> bool:
        """Evaluate a ``when=`` guard (single condition or implicit ``AllOf`` list)."""
        from domovoy.plugins.callbacks.conditions import (  # noqa: PLC0415
            _normalize_when,
            evaluate_condition,
        )

        normalized = _normalize_when(when)
        if normalized is None:
            return True
        hass = self._hass if self._hass is not None and self._hass.is_enabled() else None
        return await evaluate_condition(normalized, hass=hass)

    async def _check_quiet_hours(self) -> bool:
        """Check if current time is outside configured quiet hours.

        Returns ``True`` if the current time is NOT in quiet hours
        (i.e., notification should be sent). Returns ``False`` if inside quiet hours.

        Looks for a ``notify.quiet_hours`` section in config with ``start``/``end``
        times. If not configured, returns ``True`` (no quiet hours).

        Uses the :class:`~domovoy.plugins.callbacks.conditions.TimeBetween`
        condition for window checking.
        """
        window = self.__notify.get_quiet_hours()
        if window is None:
            return True

        from domovoy.plugins.callbacks.conditions import TimeBetween  # noqa: PLC0415

        start, end = window
        try:
            in_quiet_hours = TimeBetween(start, end)()
        except (ValueError, TypeError) as exc:
            # Malformed window should never block a notification; log and send.
            self._wrapper.logger.warning(
                "Ignoring malformed notify.quiet_hours ({start!r}, {end!r}): {err}",
                start=start,
                end=end,
                err=exc,
            )
            return True

        return not in_quiet_hours
