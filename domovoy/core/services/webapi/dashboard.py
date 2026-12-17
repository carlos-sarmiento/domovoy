"""Built-in single-page web dashboard.

Serves a restrained operational UI at ``/`` (root) plus the vendored htmx asset
at ``/static/htmx.min.js``. Both are **static, unauthenticated** files that
contain no engine data. All reads and mutating actions (per-app restart, reload,
engine shutdown) are performed by the page's JavaScript against the existing
GraphQL endpoint (``/graphql``), using a bearer token when one is stored in the
browser. The security boundary is unchanged: this module adds no auth middleware
and no new secret.

Token UX (single-user LAN deployment): the page reads a one-time ``?token=``
query param, stores it in ``localStorage``, strips it from the URL via
``history.replaceState``, and sends it as ``Authorization: Bearer`` on GraphQL
calls when present. On a 401 it clears the stored token and shows a token prompt.
Query-param tokens can land in proxy/access logs — documented in the guide.
"""

from __future__ import annotations

from pathlib import Path

from aiohttp import web

# Root route for the dashboard HTML page. Verified safe against existing routes:
# today's routes are all prefixed (/graphql, /apps/{app_name}/... webhooks,
# /mcp, /healthz, /logs/stream) and nothing else serves "/".
DASHBOARD_PATH = "/"
# Static assets (vendored htmx) live under this prefix.
STATIC_PATH_PREFIX = "/static"
HTMX_PATH = "/static/htmx.min.js"

_STATIC_DIR = Path(__file__).parent / "static"
_INDEX_HTML_PATH = _STATIC_DIR / "index.html"
_HTMX_JS_PATH = _STATIC_DIR / "htmx.min.js"


async def dashboard_index_handler(_request: web.Request) -> web.Response:
    """Serve the dashboard single-page HTML (static, unauthenticated)."""
    html = _INDEX_HTML_PATH.read_text(encoding="utf-8")
    return web.Response(
        status=200,
        content_type="text/html",
        charset="utf-8",
        text=html,
        headers={"Cache-Control": "no-cache"},
    )


async def htmx_asset_handler(_request: web.Request) -> web.Response:
    """Serve the vendored htmx.min.js asset (static, unauthenticated)."""
    js = _HTMX_JS_PATH.read_text(encoding="utf-8")
    return web.Response(
        status=200,
        content_type="application/javascript",
        charset="utf-8",
        text=js,
        headers={"Cache-Control": "public, max-age=86400"},
    )


def register_dashboard_routes(app: web.Application) -> None:
    """Mount the dashboard page and its static asset on ``app``.

    Registers exactly two GET routes (``/`` and ``/static/htmx.min.js``). No
    middleware is added — both routes are static files with no engine data.
    """
    app.router.add_get(DASHBOARD_PATH, dashboard_index_handler)
    app.router.add_get(HTMX_PATH, htmx_asset_handler)
