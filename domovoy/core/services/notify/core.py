"""Engine-owned notification coordinator.

:class:`NotifyCore` holds the resolved channel map built from ``config.yml``
``notify:`` and dispatches ``send()`` calls to the appropriate provider.  It
does not own any connection resources — all I/O goes through the shared
:class:`~domovoy.core.services.http.core.HttpCore` session.

Provider secrets (ntfy access token, Telegram bot token, Pushover keys) are
stored as ``str | SecretRef`` and resolved at send time, so vault hot-reload
rotates credentials without restarting apps.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from domovoy.core.configuration import get_main_config
from domovoy.core.logging import get_logger
from domovoy.core.services.notify.exceptions import NotifyError
from domovoy.core.services.notify.providers import (
    Priority,
    send_event_webhook,
    send_ntfy,
    send_pushover,
    send_telegram,
)

if TYPE_CHECKING:
    from domovoy.core.configuration import NotifyConfig
    from domovoy.core.services.http.core import HttpCore
    from domovoy.core.services.secrets.secret_ref import SecretRef

_logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Internal channel descriptors (parsed from config once, reused per send)
# ---------------------------------------------------------------------------


@dataclass
class _NtfyChannel:
    name: str
    url: str
    topic: str
    token: str | SecretRef | None


@dataclass
class _TelegramChannel:
    name: str
    bot_token: str | SecretRef
    chat_id: str | int


@dataclass
class _PushoverChannel:
    name: str
    user_key: str | SecretRef
    api_token: str | SecretRef


@dataclass
class _EventWebhookChannel:
    """An event webhook channel: posts ``notification/notify`` events to the hub.

    Both ``url`` and ``token`` may be vaulted, since a deployment may keep the
    hub URL alongside its provider token in the secrets file.
    """

    name: str
    url: str | SecretRef
    token: str | SecretRef


_AnyChannel = _NtfyChannel | _TelegramChannel | _PushoverChannel | _EventWebhookChannel


def _coerce_secret(name: str, field: str, value: Any) -> Any:  # noqa: ANN401
    """Coerce the config mapping form ``{secret: <vault-key>}`` into a SecretRef.

    Plain strings (and ``None``) pass through unchanged; already-constructed
    ``SecretRef`` instances pass through too (programmatic config / tests).
    Any other shape is a config error.
    """
    from domovoy.core.services.secrets.secret_ref import SecretRef  # noqa: PLC0415

    if value is None or isinstance(value, str | SecretRef):
        return value
    if isinstance(value, dict) and set(value.keys()) == {"secret"} and isinstance(value["secret"], str):
        return SecretRef(value["secret"])
    msg = f"notify.channels.{name}.{field}: expected a string or {{secret: <vault-key>}}, got {type(value).__name__}"
    raise ValueError(msg)


def _build_channel(name: str, raw: dict[str, Any]) -> _AnyChannel:
    """Parse a raw channel config dict into a typed channel descriptor.

    Called once at engine startup (or on config reload) so the hot send path
    never does dict lookups.
    """
    provider_type = raw.get("type", "")
    if provider_type == "ntfy":
        url = raw.get("url")
        topic = raw.get("topic")
        if not url or not topic:
            msg = f"notify.channels.{name}: ntfy channels require 'url' and 'topic'"
            raise ValueError(msg)
        return _NtfyChannel(
            name=name,
            url=url,
            topic=topic,
            token=_coerce_secret(name, "token", raw.get("token")),
        )

    if provider_type == "telegram":
        bot_token = _coerce_secret(name, "bot_token", raw.get("bot_token"))
        chat_id = raw.get("chat_id")
        if not bot_token or chat_id is None:
            msg = f"notify.channels.{name}: telegram channels require 'bot_token' and 'chat_id'"
            raise ValueError(msg)
        return _TelegramChannel(name=name, bot_token=bot_token, chat_id=chat_id)

    if provider_type == "pushover":
        user_key = _coerce_secret(name, "user_key", raw.get("user_key"))
        api_token = _coerce_secret(name, "api_token", raw.get("api_token"))
        if not user_key or not api_token:
            msg = f"notify.channels.{name}: pushover channels require 'user_key' and 'api_token'"
            raise ValueError(msg)
        return _PushoverChannel(name=name, user_key=user_key, api_token=api_token)

    if provider_type == "event_webhook":
        # Both fields accept the {secret: <vault-key>} mapping form: a deployment
        # may vault the hub URL together with its provider token.
        url = _coerce_secret(name, "url", raw.get("url"))
        token = _coerce_secret(name, "token", raw.get("token"))
        if not url or not token:
            msg = f"notify.channels.{name}: event_webhook channels require 'url' and 'token'"
            raise ValueError(msg)
        return _EventWebhookChannel(name=name, url=url, token=token)

    msg = f"notify.channels.{name}: unknown provider type {provider_type!r}"
    raise ValueError(msg)


class NotifyCore:
    """Engine-owned notification coordinator.

    Built once from :class:`~domovoy.core.configuration.NotifyConfig` and
    injected into each :class:`~domovoy.plugins.notify.NotifyPlugin`.  The
    core is stateless at send time — the channel map is immutable and all I/O
    delegates to :class:`~domovoy.core.services.http.core.HttpCore`.
    """

    __channels: dict[str, _AnyChannel]
    __default_channel: str | None
    __http: HttpCore

    def __init__(self, config: NotifyConfig, http: HttpCore) -> None:
        self.__http = http
        self.__default_channel = config.default
        self.__quiet_hours = config.quiet_hours

        self.__channels = {}
        for name, raw in config.channels.items():
            if not isinstance(raw, dict):
                msg = f"notify.channels.{name}: expected a mapping, got {type(raw).__name__}"
                raise TypeError(msg)
            self.__channels[name] = _build_channel(name, raw)

    # ------------------------------------------------------------------
    # Public send API (called by NotifyPlugin)
    # ------------------------------------------------------------------

    def get_channel_names(self) -> list[str]:
        """Return sorted channel names (for diagnostics/tests)."""
        return sorted(self.__channels)

    def get_default_channel(self) -> str | None:
        """Return the configured default channel name, or ``None``."""
        return self.__default_channel

    def get_quiet_hours(self) -> tuple[str, str] | None:
        """Return the configured ``(start, end)`` quiet-hours window, or ``None``.

        Both values are ``"HH:MM"`` / ``"HH:MM:SS"`` strings; the window is
        half-open (end exclusive) and may wrap midnight.
        """
        if not self.__quiet_hours:
            return None
        return str(self.__quiet_hours["start"]), str(self.__quiet_hours["end"])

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
        source_app: str | None = None,
    ) -> None:
        """Deliver a notification through the named (or default) channel.

        Args:
            message: Notification body text.
            channel: Channel name as configured under ``notify.channels``.
                     When ``None``, the configured ``notify.default`` is used.
            title: Optional notification title (provider-dependent rendering).
            priority: Cross-provider :class:`~.providers.Priority` value.
            tags: Optional list of tags; used by ntfy (emoji shortcodes) and
                  published to the hub as ``data.tags`` for rules to match on.
            click: Optional URL to open on tap; currently only used by ntfy.
            speak: Ask for this notification to be spoken out loud. Only
                   consumed by the hub, as ``data.speak``; ``None`` leaves the
                   decision to the receiving rule.
            source_app: Name of the app producing the notification, published to
                   the hub as ``key.value``. :class:`~domovoy.plugins.notify.NotifyPlugin`
                   always supplies it; a direct core caller may omit it.

        Raises:
            :class:`~domovoy.core.services.notify.exceptions.NotifyError`:
                When the delivery attempt fails.  The error carries the channel
                name and provider type without leaking credentials.

        """
        # Dry-run guard — log and skip the send.
        # Safely fall back to False when config is unavailable (test isolation).
        try:
            _dry_run = get_main_config().dry_run
        except Exception:  # pylint: disable=broad-except
            _dry_run = False
        if _dry_run:
            _logger.info(
                "DRY-RUN: would send notify(channel={channel}, message={message!r})",
                channel=channel or self.__default_channel or "<default>",
                message=message,
            )
            return

        resolved_channel = channel or self.__default_channel
        if resolved_channel is None:
            msg = (
                "No channel specified and no default channel is configured. "
                "Pass channel=... or set notify.default in config.yml."
            )
            raise NotifyError(msg, channel="<none>", provider="<none>")

        descriptor = self.__channels.get(resolved_channel)
        if descriptor is None:
            known = ", ".join(sorted(self.__channels)) or "<none>"
            msg = f"Notification channel {resolved_channel!r} is not configured. Known channels: {known}"
            raise NotifyError(msg, channel=resolved_channel, provider="<none>")

        await self.__dispatch(
            descriptor,
            message,
            title=title,
            priority=priority,
            tags=tags,
            click=click,
            speak=speak,
            source_app=source_app,
        )

    async def __dispatch(
        self,
        channel: _AnyChannel,
        message: str,
        *,
        title: str | None,
        priority: Priority,
        tags: list[str] | None,
        click: str | None,
        speak: bool | None,
        source_app: str | None,
    ) -> None:
        if isinstance(channel, _NtfyChannel):
            await send_ntfy(
                self.__http,
                channel=channel.name,
                url=channel.url,
                topic=channel.topic,
                message=message,
                title=title,
                priority=priority,
                tags=tags,
                click=click,
                token=channel.token,
            )
        elif isinstance(channel, _TelegramChannel):
            await send_telegram(
                self.__http,
                channel=channel.name,
                bot_token=channel.bot_token,
                chat_id=channel.chat_id,
                message=message,
                title=title,
                priority=priority,
            )
        elif isinstance(channel, _PushoverChannel):
            await send_pushover(
                self.__http,
                channel=channel.name,
                user_key=channel.user_key,
                api_token=channel.api_token,
                message=message,
                title=title,
                priority=priority,
            )
        elif isinstance(channel, _EventWebhookChannel):
            await send_event_webhook(
                self.__http,
                channel=channel.name,
                url=channel.url,
                token=channel.token,
                message=message,
                # The app name is the hub event key; the engine itself is the
                # fallback for the rare caller that is not an app.
                source_app=source_app or "domovoy",
                title=title,
                priority=priority,
                tags=tags,
                speak=speak,
            )
        else:  # pragma: no cover
            msg = f"Unhandled channel type: {type(channel).__name__}"
            raise NotifyError(msg, channel=channel.name, provider="unknown")
