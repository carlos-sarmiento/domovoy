from __future__ import annotations

from domovoy.core.errors import DomovoyError


class NotifyError(DomovoyError):
    """Raised when a notification delivery attempt fails.

    Carries the channel name and provider type so callers can log useful
    context without leaking credentials.  When the failure came from an HTTP
    response, ``status`` is populated; for connection/timeout failures it is
    ``None``.
    """

    def __init__(
        self,
        message: str,
        *,
        channel: str,
        provider: str,
        status: int | None = None,
    ) -> None:
        self.channel = channel
        self.provider = provider
        self.status = status

        detail = f"Notification via channel={channel!r} provider={provider!r} failed: {message}"
        if status is not None:
            detail = f"Notification via channel={channel!r} provider={provider!r} returned HTTP {status}: {message}"

        super().__init__(detail)
