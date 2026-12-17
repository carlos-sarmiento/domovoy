"""Notification provider implementations for ``self.notify``.

Each provider receives a resolved :class:`~domovoy.core.services.http.core.HttpCore`
and delivers a single notification.  Providers never manage sessions or
credentials beyond what's passed in; ``SecretRef`` resolution always happens at
send time so vault hot-reload rotates tokens for free.

Supported providers:

- :func:`send_ntfy` — one HTTP POST to a ntfy.sh-compatible server.
- :func:`send_telegram` — Telegram Bot API ``sendMessage``.
- :func:`send_pushover` — Pushover API ``messages.json``.
- :func:`send_event_webhook` — publish a ``notification/notify`` event to an
  event hub, whose rules own the routing (phone push, speech, chat).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import IntEnum
from typing import TYPE_CHECKING

from domovoy.applications.types import Interval, Retry
from domovoy.core.logging import get_logger
from domovoy.core.services.http.auth import BearerAuth, resolve_secret
from domovoy.core.services.http.exceptions import HttpRequestError
from domovoy.core.services.notify.exceptions import NotifyError

_logger = get_logger(__name__)

if TYPE_CHECKING:
    from domovoy.core.services.http.core import HttpCore
    from domovoy.core.services.secrets.secret_ref import SecretRef


# ---------------------------------------------------------------------------
# Priority enum — shared across providers; providers map to their own scale.
# ---------------------------------------------------------------------------


class Priority(IntEnum):
    """Cross-provider notification priority.

    Providers map this to their own scale at delivery time:

    - ntfy: ``min`` / ``low`` / ``default`` / ``high`` / ``urgent`` (with APNS/FCM push).
    - Telegram: message parse mode is unaffected by priority; urgent prepends "URGENT: ".
    - Pushover: ``-2`` / ``-1`` / ``0`` / ``1`` / ``2``.
    """

    MIN = -2
    LOW = -1
    DEFAULT = 0
    HIGH = 1
    URGENT = 2


# ---------------------------------------------------------------------------
# ntfy provider
# ---------------------------------------------------------------------------

_NTFY_PRIORITY_MAP: dict[Priority, str] = {
    Priority.MIN: "min",
    Priority.LOW: "low",
    Priority.DEFAULT: "default",
    Priority.HIGH: "high",
    Priority.URGENT: "urgent",
}


async def send_ntfy(
    http: HttpCore,
    *,
    channel: str,
    url: str,
    topic: str,
    message: str,
    title: str | None = None,
    priority: Priority = Priority.DEFAULT,
    tags: list[str] | None = None,
    click: str | None = None,
    token: str | SecretRef | None = None,
) -> None:
    """Send a notification via a ntfy-compatible HTTP endpoint.

    Constructs the request from headers only (no JSON body) so the entire
    ntfy wire format is captured in stdlib types.  ``token`` may be a plain
    string or a ``SecretRef`` resolved at send time.

    Args:
        http: Shared engine-owned ``HttpCore``.
        channel: Channel name used in error messages (never sent on the wire).
        url: ntfy server base URL (e.g. ``https://ntfy.sh``).
        topic: ntfy topic — the last path segment of the push URL.
        message: Notification body.
        title: Optional notification title.
        priority: Cross-provider ``Priority`` enum value.
        tags: Optional list of ntfy emoji-shortcode tags.
        click: Optional URL to open when the notification is tapped.
        token: Optional bearer token (plain string or ``SecretRef``).

    """
    headers: dict[str, str] = {
        "X-Priority": _NTFY_PRIORITY_MAP[priority],
    }
    if title is not None:
        headers["X-Title"] = title
    if tags:
        headers["X-Tags"] = ",".join(tags)
    if click is not None:
        headers["X-Click"] = click

    endpoint = f"{url.rstrip('/')}/{topic}"
    auth = BearerAuth(token) if token is not None else None

    try:
        await http.request(
            "POST",
            endpoint,
            data=message.encode("utf-8"),
            headers=headers,
            auth=auth,
        )
    except HttpRequestError as e:
        raise NotifyError(
            str(e),
            channel=channel,
            provider="ntfy",
            status=e.status,
        ) from e


# ---------------------------------------------------------------------------
# Telegram provider
# ---------------------------------------------------------------------------

# Module-level so tests can point it at a local fake server.
_TELEGRAM_API_BASE = "https://api.telegram.org"


async def send_telegram(
    http: HttpCore,
    *,
    channel: str,
    bot_token: str | SecretRef,
    chat_id: str | int,
    message: str,
    title: str | None = None,
    priority: Priority = Priority.DEFAULT,
) -> None:
    """Send a message via the Telegram Bot API.

    Urgent priority prepends ``"URGENT: "`` to the title/message so it
    stands out in the chat thread (Telegram has no native push-priority
    mechanism).

    Args:
        http: Shared engine-owned ``HttpCore``.
        channel: Channel name used in error messages.
        bot_token: Telegram Bot API token (plain string or ``SecretRef``).
        chat_id: Destination chat or group id.
        message: Notification body.
        title: Optional bold header line prepended to the message.
        priority: Cross-provider priority; ``URGENT`` prepends a marker.

    """
    resolved_token = resolve_secret(bot_token)
    url = f"{_TELEGRAM_API_BASE}/bot{resolved_token}/sendMessage"

    # Compose text: optional title + priority marker + body.
    prefix = ""
    if priority == Priority.URGENT:
        prefix = "URGENT: "
    if title:
        text = f"*{prefix}{title}*\n{message}"
        parse_mode = "MarkdownV2"
    elif prefix:
        text = f"{prefix}{message}"
        parse_mode = None
    else:
        text = message
        parse_mode = None

    payload: dict[str, object] = {"chat_id": chat_id, "text": text}
    if parse_mode is not None:
        payload["parse_mode"] = parse_mode

    try:
        await http.request("POST", url, json=payload)
    except HttpRequestError as e:
        # The bot token is embedded in the Telegram API URL, and
        # HttpRequestError's message includes the URL. Redact it so the token
        # never reaches logs or callback exception instrumentation.
        redacted = str(e).replace(resolved_token, "<bot_token>")
        raise NotifyError(
            redacted,
            channel=channel,
            provider="telegram",
            status=e.status,
        ) from e


# ---------------------------------------------------------------------------
# Pushover provider
# ---------------------------------------------------------------------------

_PUSHOVER_PRIORITY_MAP: dict[Priority, int] = {
    Priority.MIN: -2,
    Priority.LOW: -1,
    Priority.DEFAULT: 0,
    Priority.HIGH: 1,
    Priority.URGENT: 2,
}

_PUSHOVER_MESSAGES_URL = "https://api.pushover.net/1/messages.json"

# Pushover emergency (priority 2) requires retry + expiry parameters.
_PUSHOVER_EMERGENCY_RETRY = 30
_PUSHOVER_EMERGENCY_EXPIRE = 3600


async def send_pushover(
    http: HttpCore,
    *,
    channel: str,
    user_key: str | SecretRef,
    api_token: str | SecretRef,
    message: str,
    title: str | None = None,
    priority: Priority = Priority.DEFAULT,
) -> None:
    """Send a notification via the Pushover API.

    Pushover's priority 2 (emergency / urgent) requires ``retry`` and
    ``expire`` parameters; sensible defaults are supplied automatically.

    Args:
        http: Shared engine-owned ``HttpCore``.
        channel: Channel name used in error messages.
        user_key: Pushover user or group key (plain string or ``SecretRef``).
        api_token: Pushover application API token (plain string or ``SecretRef``).
        message: Notification body.
        title: Optional notification title.
        priority: Cross-provider priority.

    """
    pushover_priority = _PUSHOVER_PRIORITY_MAP[priority]
    payload: dict[str, object] = {
        "token": resolve_secret(api_token),
        "user": resolve_secret(user_key),
        "message": message,
        "priority": pushover_priority,
    }
    if title is not None:
        payload["title"] = title
    # Emergency priority requires retry/expire (Pushover API rejects without them).
    if pushover_priority == _PUSHOVER_PRIORITY_MAP[Priority.URGENT]:
        payload["retry"] = _PUSHOVER_EMERGENCY_RETRY
        payload["expire"] = _PUSHOVER_EMERGENCY_EXPIRE

    try:
        await http.request("POST", _PUSHOVER_MESSAGES_URL, json=payload)
    except HttpRequestError as e:
        raise NotifyError(
            str(e),
            channel=channel,
            provider="pushover",
            status=e.status,
        ) from e


# ---------------------------------------------------------------------------
# Event webhook provider (rule-based notification hub)
# ---------------------------------------------------------------------------

#: Event vocabulary for notifications.  ``notification`` /
#: ``notify`` with ``key.type = "source"`` and ``key.value`` set to the calling
#: app name is the contract every hub routing rule matches on, so these
#: literals are wire format, not decoration.
EVENT_WEBHOOK_CATEGORY = "notification"
EVENT_WEBHOOK_EVENT_TYPE = "notify"
EVENT_WEBHOOK_KEY_TYPE = "source"

#: Provider event ingest path, appended to the channel ``url``.
EVENT_WEBHOOK_EVENTS_PATH = "/v1/events"

#: Event hub priorities are 1-5 (1 = least urgent).  The cross-provider
#: :class:`Priority` enum is centred on ``DEFAULT``, which therefore lands in
#: the middle of the 1-5 scale.
_EVENT_WEBHOOK_PRIORITY_MAP: dict[Priority, int] = {
    Priority.MIN: 1,
    Priority.LOW: 2,
    Priority.DEFAULT: 3,
    Priority.HIGH: 4,
    Priority.URGENT: 5,
}

#: Publishing runs inside an app callback, so a slow or down hub must not
#: wedge the app: one short timeout and a brief, bounded retry schedule.
#: Worst case is roughly 3 attempts x 3 s plus ~0.6 s of backoff.  Only
#: transient failures (connection errors, timeouts, 429, 5xx) are retried, and
#: the hub answers 2xx for both a new and a duplicate ``event_id``, so retrying
#: a request that already landed is harmless.
_EVENT_WEBHOOK_TIMEOUT = Interval(seconds=3)
_EVENT_WEBHOOK_RETRY = Retry(
    attempts=3,
    backoff=Interval(milliseconds=200),
    backoff_multiplier=2.0,
    max_backoff=Interval(seconds=1),
)


def _event_webhook_timestamp() -> str:
    """Return the current UTC instant as an ISO-8601 string with a ``Z`` offset."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _redact_event_webhook_url(text: str, resolved_url: str) -> str:
    """Replace the hub URL (with and without a trailing slash) by a placeholder."""
    for candidate in sorted({resolved_url, resolved_url.rstrip("/")}, key=len, reverse=True):
        if candidate:
            text = text.replace(candidate, "<event_webhook_url>")
    return text


async def send_event_webhook(
    http: HttpCore,
    *,
    channel: str,
    url: str | SecretRef,
    token: str | SecretRef,
    message: str,
    source_app: str,
    title: str | None = None,
    priority: Priority = Priority.DEFAULT,
    tags: list[str] | None = None,
    speak: bool | None = None,
    event_id: str | None = None,
    occurred_at: str | None = None,
) -> None:
    """Publish a ``notification/notify`` event to an event hub endpoint.

    The hub is a rule-based notification router: Domovoy publishes *what*
    happened and hub rules decide *where* it goes (phone push, speech, chat,
    alerts).  ``POST {url}/v1/events`` with a bearer token
    carries:

    - ``event_id``: a UUIDv7 string so the hub can dedupe repeated publishes of
      the same event.  Pass one explicitly to make a publish idempotent across
      retries; the default is a fresh UUIDv7.
    - ``key``: ``{"type": "source", "value": source_app}`` — the app that
      produced the notification, which is what rules route on.
    - ``data``: ``tags``, ``priority`` (1-5), optional ``title``, optional
      ``speak`` (whether the house should say it out loud).

    Args:
        http: Shared engine-owned ``HttpCore``.
        channel: Channel name used in error messages (never sent on the wire).
        url: Event hub base URL (e.g. ``https://events.example.com``); ``/v1/events``
            is appended.  May be a ``SecretRef`` when the URL is vaulted.
        token: Provider bearer token (plain string or ``SecretRef``).
        message: Notification body, sent as the event ``message``.
        source_app: Name of the app that produced this notification.
        title: Optional ``data.title``.
        priority: Cross-provider priority, mapped onto a 1-5 scale.
        tags: Optional ``data.tags`` list for hub rules to match on.
        speak: Optional ``data.speak`` flag; omitted when ``None`` so the
            receiving rule keeps its own default.
        event_id: Optional explicit event id for idempotent republish.
        occurred_at: Optional ISO-8601 timestamp; defaults to now in UTC.

    Raises:
        NotifyError: When the event did not reach the hub.  Never carries the
            bearer token.

    """
    data: dict[str, object] = {
        "tags": list(tags or []),
        "priority": _EVENT_WEBHOOK_PRIORITY_MAP[priority],
    }
    if title is not None:
        data["title"] = title
    if speak is not None:
        data["speak"] = speak

    payload: dict[str, object] = {
        "event_id": event_id or str(uuid.uuid7()),
        "category": EVENT_WEBHOOK_CATEGORY,
        "event_type": EVENT_WEBHOOK_EVENT_TYPE,
        "key": {"type": EVENT_WEBHOOK_KEY_TYPE, "value": source_app},
        "occurred_at": occurred_at or _event_webhook_timestamp(),
        "message": message,
        "data": data,
    }

    resolved_url = resolve_secret(url)
    endpoint = f"{resolved_url.rstrip('/')}{EVENT_WEBHOOK_EVENTS_PATH}"

    try:
        await http.request(
            "POST",
            endpoint,
            json=payload,
            auth=BearerAuth(token),
            timeout=_EVENT_WEBHOOK_TIMEOUT,
            retries=_EVENT_WEBHOOK_RETRY,
        )
    except HttpRequestError as e:
        # A non-2xx or an unreachable hub means the event never entered the hub,
        # so no rule can run.  Log it and raise: callers for which the
        # notification is best-effort (most home automations) catch this and carry on.
        # The hub URL may come from the vault and HttpRequestError's message
        # includes it, so redact it the same way send_telegram redacts its token.
        redacted = _redact_event_webhook_url(str(e), resolved_url)
        _logger.warning(
            "Event webhook publish failed on channel {channel} from app {source_app}: {err}",
            channel=channel,
            source_app=source_app,
            err=redacted,
        )
        raise NotifyError(
            redacted,
            channel=channel,
            provider="event_webhook",
            status=e.status,
        ) from e
