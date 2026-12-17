import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from domovoy.core.services.secrets.secret_ref import SecretRef
from domovoy.core.services.webapi.mcp.auth import bearer_token_middleware


@pytest.fixture
async def client():
    app = web.Application(middlewares=[bearer_token_middleware("correct-token", path_prefix="/mcp")])

    async def mcp_handler(request: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def health_handler(request: web.Request) -> web.Response:
        return web.Response(text="public")

    async def mcpfoo_handler(request: web.Request) -> web.Response:
        return web.Response(text="not-mcp")

    app.router.add_post("/mcp", mcp_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_get("/mcpfoo", mcpfoo_handler)

    async with TestClient(TestServer(app)) as c:
        yield c


async def test_mcp_request_without_token_is_401(client):
    resp = await client.post("/mcp", json={})
    assert resp.status == 401


async def test_mcp_request_with_wrong_token_is_401(client):
    resp = await client.post("/mcp", json={}, headers={"Authorization": "Bearer wrong"})
    assert resp.status == 401


async def test_mcp_request_with_correct_token_passes(client):
    resp = await client.post("/mcp", json={}, headers={"Authorization": "Bearer correct-token"})
    assert resp.status == 200


async def test_non_mcp_path_is_not_gated(client):
    resp = await client.get("/health")
    assert resp.status == 200


async def test_mcp_lookalike_path_is_not_gated(client):
    resp = await client.get("/mcpfoo")
    assert resp.status == 200


async def test_empty_expected_token_raises():
    with pytest.raises(ValueError, match="non-empty"):
        bearer_token_middleware("", path_prefix="/mcp")


async def test_missing_expected_token_denies_with_403():
    app = web.Application(middlewares=[bearer_token_middleware(None, path_prefix="/mcp")])

    async def mcp_handler(request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_post("/mcp", mcp_handler)

    async with TestClient(TestServer(app)) as c:
        resp = await c.post("/mcp", json={}, headers={"Authorization": "Bearer anything"})

    assert resp.status == 403


async def test_secret_ref_token_rotates_without_rebuilding_middleware():
    secrets = {"mcp_token": "first"}
    token = SecretRef("mcp_token")
    token._bind(lambda key: secrets[key])

    app = web.Application(middlewares=[bearer_token_middleware(token, path_prefix="/mcp")])

    async def mcp_handler(request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_post("/mcp", mcp_handler)

    async with TestClient(TestServer(app)) as c:
        first = await c.post("/mcp", json={}, headers={"Authorization": "Bearer first"})
        secrets["mcp_token"] = "second"  # noqa: S105
        old = await c.post("/mcp", json={}, headers={"Authorization": "Bearer first"})
        second = await c.post("/mcp", json={}, headers={"Authorization": "Bearer second"})

    assert first.status == 200
    assert old.status == 401
    assert second.status == 200
