from __future__ import annotations

import base64
from dataclasses import dataclass

from domovoy.core.services.secrets.secret_ref import SecretRef

# A secret-bearing value can be either a plain string or a SecretRef that
# resolves lazily from the vault (so vault hot-reload rotates credentials for
# free). Resolution always happens at request time, never at construction.
SecretValue = str | SecretRef


def resolve_secret(value: SecretValue) -> str:
    """Resolve a SecretValue to its plaintext string at request time.

    SecretRef resolution is intentionally deferred to the moment a request is
    made so that vault hot-reload rotates HTTP credentials without restarting
    apps.
    """
    if isinstance(value, SecretRef):
        return value.value
    return value


class HttpAuth:
    """Base class for HTTP auth strategies.

    An auth strategy contributes headers to an outgoing request. Concrete
    subclasses resolve any SecretRef lazily at request time via
    :meth:`apply_headers`.
    """

    def apply_headers(self, headers: dict[str, str]) -> None:
        """Mutate ``headers`` in place to add this strategy's auth header(s).

        Called once per request attempt so SecretRef values are always fresh.
        """
        raise NotImplementedError


@dataclass
class BearerAuth(HttpAuth):
    """``Authorization: Bearer <token>`` auth. Token may be a SecretRef."""

    token: SecretValue

    def apply_headers(self, headers: dict[str, str]) -> None:
        headers["Authorization"] = f"Bearer {resolve_secret(self.token)}"


@dataclass
class BasicAuth(HttpAuth):
    """HTTP Basic auth. Username and/or password may be SecretRefs."""

    username: SecretValue
    password: SecretValue

    def apply_headers(self, headers: dict[str, str]) -> None:
        raw = f"{resolve_secret(self.username)}:{resolve_secret(self.password)}"
        encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {encoded}"


@dataclass
class HeaderAuth(HttpAuth):
    """Arbitrary single-header auth (e.g. ``X-API-Key``). Value may be a SecretRef."""

    header: str
    value: SecretValue

    def apply_headers(self, headers: dict[str, str]) -> None:
        headers[self.header] = resolve_secret(self.value)


def resolve_auth_argument(
    bearer: SecretValue | None,
    auth: HttpAuth | None,
) -> HttpAuth | None:
    """Normalize the two convenience auth arguments into a single HttpAuth.

    ``bearer`` is a shorthand for ``auth=BearerAuth(bearer)``. It is an error to
    pass both.
    """
    if bearer is not None and auth is not None:
        msg = "Pass either 'bearer' or 'auth', not both."
        raise ValueError(msg)

    if bearer is not None:
        return BearerAuth(bearer)

    return auth
