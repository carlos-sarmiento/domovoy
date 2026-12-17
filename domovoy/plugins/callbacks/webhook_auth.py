"""Per-webhook authentication policy objects.

Webhook auth policies perform per-webhook authentication *before* body
deserialization and callback invocation.  Each policy is passed as
``auth=...`` to :meth:`~domovoy.plugins.callbacks.CallbacksPlugin.listen_webhook`
and evaluated by :meth:`~domovoy.core.services.callback_register.CallbackRegister.invoke_webhook`
against the raw bytes of the incoming request.

Three policy types are supported:

- :class:`BearerToken` — ``Authorization: Bearer <token>`` header (the same
  mechanism that guards the global webhook gate).
- :class:`QueryToken` — a named query-parameter token
  (e.g. ``?token=<value>``), useful for webhook senders that cannot set headers.
- :class:`HmacSha256` — GitHub / Stripe-style HMAC-SHA-256 body signature
  carried in a configurable header (default ``X-Hub-Signature-256``).  The
  HMAC is computed over the **raw request body bytes** before any parsing, so
  body-integrity is preserved exactly as the sender computed it.

All comparisons use :func:`hmac.compare_digest` to prevent timing attacks.
Secret values are resolved lazily from the vault on every request via
:data:`SecretValue` (``str | SecretRef``), so a vault hot-reload rotates
webhook secrets without restarting apps.

Auth failures:

- ``401 Unauthorized`` — token/signature is absent or does not match.
- ``403 Forbidden`` — the expected secret could not be resolved (vault
  misconfigured or key missing).  The app is running; the secret is just
  unavailable right now.

No expected value is ever included in an error response body or log line.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field

from domovoy.applications.types import Interval
from domovoy.core.services.secrets.secret_ref import SecretRef

# A secret-bearing value: either a plain string or a SecretRef resolved
# lazily from the vault.  This is intentionally the same shape as
# domovoy.core.services.http.auth.SecretValue so both subsystems share
# the same mental model without a shared import.
SecretValue = str | SecretRef


@dataclass
class RateLimit:
    """Per-path sliding-window rate limiter.

    Maintains an in-memory deque of request timestamps and enforces a
    ``requests`` per ``per`` window policy.  State lives on the instance, so
    it is reset automatically on app reload (a fresh
    :class:`~domovoy.core.app_infra.WebhookCallbackRegistration` always carries
    a fresh ``RateLimit`` object).

    Args:
        requests: Maximum number of requests allowed inside the window.
        per: Time window as an :class:`~domovoy.applications.types.Interval`.

    Example::

        from domovoy.applications.types import Interval
        from domovoy.plugins.callbacks.webhook_auth import RateLimit

        self.callbacks.listen_webhook(
            "doorbell",
            self._on_ring,
            rate_limit=RateLimit(requests=5, per=Interval(minutes=1)),
        )

    """

    requests: int
    per: Interval
    _timestamps: deque[float] = field(default_factory=deque, init=False, repr=False, compare=False)

    def check(self, now: float | None = None) -> float | None:
        """Check whether the request is within the rate limit.

        Returns ``None`` when allowed, or a ``retry_after_seconds`` float when
        the limit is exceeded.

        Args:
            now: Monotonic clock value (``time.monotonic()``).  Defaults to the
                current monotonic time when ``None``.

        Returns:
            ``None`` when the request is allowed (the timestamp is recorded).
            A non-negative ``float`` representing seconds until the oldest slot
            expires when the limit is exceeded.

        """
        if now is None:
            now = time.monotonic()
        window = self.per.total_seconds()
        cutoff = now - window
        # Evict expired timestamps from the left of the deque.
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()
        if len(self._timestamps) >= self.requests:
            # The oldest slot expires at _timestamps[0] + window.
            # When the deque is empty (requests=0 edge case), return the full window.
            retry_after = self._timestamps[0] + window - now if self._timestamps else window
            return max(0.0, retry_after)
        self._timestamps.append(now)
        return None

_ERR_UNAUTHORIZED = json.dumps({"error": "Unauthorized"})
_ERR_CONFIG = json.dumps({"error": "Webhook auth configuration error"})


def _resolve(value: SecretValue) -> str:
    """Resolve a SecretValue to its plaintext string at call time.

    SecretRef resolution is deferred so vault hot-reload rotates webhook
    secrets for free.
    """
    if isinstance(value, SecretRef):
        return value.value
    return value


@dataclass(frozen=True)
class WebhookAuthPolicy:
    """Abstract base for per-webhook authentication policies.

    Concrete subclasses implement :meth:`check` to verify the incoming
    request and return a ``(status_code, json_error_body)`` pair on failure.
    """

    def check(
        self,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        raw_body: bytes,
        webhook_path: str,
    ) -> tuple[int, str] | None:
        """Verify the request.

        Returns:
            ``None`` if the request passes authentication.
            A ``(status_code, json_error_body)`` pair if authentication fails.

        """
        raise NotImplementedError


@dataclass(frozen=True)
class BearerToken(WebhookAuthPolicy):
    """Require an ``Authorization: Bearer <token>`` header.

    Args:
        token: The expected token, as a plain string or a
            :class:`~domovoy.core.services.secrets.secret_ref.SecretRef`.
        header: The header name.  Defaults to ``"Authorization"`` (standard).
            Override when a provider sends the token in a non-standard header
            such as ``X-API-Key``.

    Example::

        from domovoy.plugins.callbacks.webhook_auth import BearerToken

        self.callbacks.listen_webhook(
            "doorbell",
            self._on_ring,
            body_type=RingPayload,
            auth=BearerToken(SecretRef("doorbell_token")),
        )

    """

    token: SecretValue
    header: str = field(default="Authorization")

    def check(
        self,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        raw_body: bytes,
        webhook_path: str,
    ) -> tuple[int, str] | None:
        # query / raw_body / webhook_path not used by bearer check
        _ = query, raw_body, webhook_path
        try:
            expected = _resolve(self.token)
        except Exception:
            return 403, _ERR_CONFIG

        if not expected:
            return 403, _ERR_CONFIG

        header_value = headers.get(self.header, "")

        # Support "Bearer <token>" for the Authorization header; raw value for custom headers.
        if self.header.lower() == "authorization":
            if not header_value.startswith("Bearer "):
                return 401, _ERR_UNAUTHORIZED
            provided = header_value[len("Bearer ") :]
        else:
            provided = header_value

        if not provided:
            return 401, _ERR_UNAUTHORIZED

        if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            return 401, _ERR_UNAUTHORIZED

        return None


@dataclass(frozen=True)
class QueryToken(WebhookAuthPolicy):
    """Require a named query-parameter token.

    Useful for webhook senders that cannot set arbitrary HTTP headers (some
    IoT firmware, redirect-based webhooks, etc.).

    Args:
        param: The query parameter name (e.g. ``"token"``).
        token: The expected value, as a plain string or a
            :class:`~domovoy.core.services.secrets.secret_ref.SecretRef`.

    Example::

        from domovoy.plugins.callbacks.webhook_auth import QueryToken

        # Webhook URL: /apps/my_app/sensor?token=<secret>
        self.callbacks.listen_webhook(
            "sensor",
            self._on_sensor,
            body_type=SensorPayload,
            auth=QueryToken("token", SecretRef("sensor_webhook_token")),
        )

    """

    param: str
    token: SecretValue

    def check(
        self,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        raw_body: bytes,
        webhook_path: str,
    ) -> tuple[int, str] | None:
        # headers / raw_body / webhook_path not used by query-token check
        _ = headers, raw_body, webhook_path
        try:
            expected = _resolve(self.token)
        except Exception:
            return 403, _ERR_CONFIG

        if not expected:
            return 403, _ERR_CONFIG

        provided = query.get(self.param, "")

        if not provided:
            return 401, _ERR_UNAUTHORIZED

        if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            return 401, _ERR_UNAUTHORIZED

        return None


def _hmac_check_sig(
    secret_value: str,
    raw_body: bytes,
    header_value: str,
    prefix: str,
) -> tuple[int, str] | None:
    """Verify the HMAC-SHA-256 signature from a request header value.

    Extracted to avoid ``PLR0911`` (too many return statements) in
    :meth:`HmacSha256.check`.  Returns ``None`` on success or a
    ``(status_code, json_error_body)`` pair on failure.
    """
    if not header_value:
        return 401, _ERR_UNAUTHORIZED

    # Strip the prefix (e.g. "sha256=") from the received header.
    if prefix:
        if not header_value.startswith(prefix):
            return 401, _ERR_UNAUTHORIZED
        provided_hex = header_value[len(prefix) :]
    else:
        provided_hex = header_value

    if not provided_hex:
        return 401, _ERR_UNAUTHORIZED

    # Compute the expected HMAC over raw body bytes.
    expected_digest = hmac.new(
        secret_value.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    # Constant-time comparison of hex strings.
    if not hmac.compare_digest(provided_hex.encode("utf-8"), expected_digest.encode("utf-8")):
        return 401, _ERR_UNAUTHORIZED

    return None


@dataclass(frozen=True)
class HmacSha256(WebhookAuthPolicy):
    """Require a GitHub / Stripe-style HMAC-SHA-256 body signature.

    The HMAC is computed over the **raw request body bytes** before any
    parsing, so the integrity check exactly reproduces what the sender
    computed.  Comparison is constant-time via :func:`hmac.compare_digest`.

    Args:
        secret: The shared HMAC secret, as a plain string or a
            :class:`~domovoy.core.services.secrets.secret_ref.SecretRef`.
        header: The header carrying the signature.  Defaults to
            ``"X-Hub-Signature-256"`` (GitHub's format).
        prefix: Optional prefix that precedes the hex digest in the header
            value.  Defaults to ``"sha256="`` (GitHub / Stripe style).  Set
            to ``""`` to accept a bare hex digest.

    Example::

        from domovoy.plugins.callbacks.webhook_auth import HmacSha256

        self.callbacks.listen_webhook(
            "github",
            self._on_push,
            body_type=PushPayload,
            auth=HmacSha256(
                secret=SecretRef("github_webhook_secret"),
                header="X-Hub-Signature-256",
            ),
        )

    """

    secret: SecretValue
    header: str = field(default="X-Hub-Signature-256")
    prefix: str = field(default="sha256=")

    def check(
        self,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        raw_body: bytes,
        webhook_path: str,
    ) -> tuple[int, str] | None:
        # query / webhook_path not used; raw_body is the signed payload
        _ = query, webhook_path
        try:
            secret_value = _resolve(self.secret)
        except Exception:
            return 403, _ERR_CONFIG

        if not secret_value:
            return 403, _ERR_CONFIG

        return _hmac_check_sig(
            secret_value,
            raw_body,
            headers.get(self.header, ""),
            self.prefix,
        )
