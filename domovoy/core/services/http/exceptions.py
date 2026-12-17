from __future__ import annotations

from domovoy.core.errors import DomovoyError

# Cap the body snippet carried on errors so that a large error page cannot bloat
# logs / exception messages. Enough to see a JSON error payload or a short HTML
# error, not a whole document.
_BODY_SNIPPET_MAX_CHARS = 500


class HttpRequestError(DomovoyError):
    """Raised for any outbound HTTP failure from the ``self.http`` plugin.

    A single error type covers non-2xx status responses, connection failures,
    and timeouts so that the existing callback exception instrumentation logs
    them usefully. When the failure carries a response, ``status`` and
    ``body_snippet`` are populated; for connection/timeout failures ``status``
    is ``None``.
    """

    def __init__(
        self,
        message: str,
        *,
        method: str,
        url: str,
        status: int | None = None,
        body_snippet: str | None = None,
    ) -> None:
        self.method = method
        self.url = url
        self.status = status
        self.body_snippet = body_snippet

        detail = f"{method} {url} failed: {message}"
        if status is not None:
            detail = f"{method} {url} returned HTTP {status}: {message}"
        if body_snippet:
            detail = f"{detail} | body: {body_snippet}"

        super().__init__(detail)


def make_body_snippet(body: str) -> str:
    """Truncate a response body to a bounded snippet for error messages."""
    snippet = body.strip()
    if len(snippet) > _BODY_SNIPPET_MAX_CHARS:
        return snippet[:_BODY_SNIPPET_MAX_CHARS] + "…"
    return snippet
