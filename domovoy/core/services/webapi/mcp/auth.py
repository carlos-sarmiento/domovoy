import hmac
from collections.abc import Callable

from aiohttp import web
from aiohttp.typedefs import Handler, Middleware

from domovoy.core.services.secrets.secret_ref import SecretRef

TokenSource = str | SecretRef | Callable[[], str | None] | None


def resolve_token(token_source: TokenSource) -> str | None:
    if token_source is None:
        return None
    if isinstance(token_source, SecretRef):
        return token_source.value
    if callable(token_source):
        return token_source()
    return token_source


def bearer_token_middleware(
    expected_token: TokenSource,
    *,
    path_prefix: str,
    path_bypass: Callable[[web.Request], bool] | None = None,
) -> Middleware:
    """Middleware that enforces bearer-token auth on requests under ``path_prefix``.

    Args:
        expected_token: The expected token, resolved lazily per request.
        path_prefix: Only requests whose path starts with this prefix are checked.
        path_bypass: Optional callable that receives the request and returns
            ``True`` when the request should skip the global gate (e.g. because
            the target webhook path has its own per-webhook auth policy).
            Per-webhook auth uses this to bypass the global webhook gate for paths
            registered with a per-path policy.

    """
    if expected_token == "":
        raise ValueError("expected_token must be non-empty")

    prefix_with_slash = path_prefix.rstrip("/") + "/"

    @web.middleware
    async def _middleware(
        request: web.Request,
        handler: Handler,
    ) -> web.StreamResponse:
        if request.path != path_prefix and not request.path.startswith(prefix_with_slash):
            return await handler(request)

        # If a per-path bypass is configured and matches, skip the
        # global gate so the per-webhook auth policy handles auth instead.
        if path_bypass is not None and path_bypass(request):
            return await handler(request)

        expected = resolve_token(expected_token)
        if not expected:
            return web.Response(status=403, text="forbidden")

        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return web.Response(status=401, text="unauthorized")

        provided = header[len("Bearer ") :].encode("utf-8")
        if not hmac.compare_digest(provided, expected.encode("utf-8")):
            return web.Response(status=401, text="unauthorized")

        return await handler(request)

    return _middleware
