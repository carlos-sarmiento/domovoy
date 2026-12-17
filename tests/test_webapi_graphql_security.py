from __future__ import annotations

from collections.abc import Callable
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from domovoy.core.configuration import GraphQLConfig, WebApiConfig, WebhooksConfig
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.core.services.webapi import build_webapi_application


def _resources(*, get_apps: AsyncMock | None = None, shutdown: object | None = None) -> DomovoyServiceResources:
    # Cast to Callable[[], None] — at runtime this is only called with a no-arg lambda
    typed_shutdown: Callable[[], None] | None = shutdown if callable(shutdown) else None  # pyright: ignore[reportAssignmentType]
    return DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=get_apps or AsyncMock(return_value={}),
        request_shutdown=typed_shutdown,
    )


def _config(
    *,
    auth_token: str | None = "good-token",  # noqa: S107
    graphql: GraphQLConfig | None = None,
) -> WebApiConfig:
    return WebApiConfig(
        auth_token=auth_token,
        graphql=graphql or GraphQLConfig(),
        webhooks=WebhooksConfig(enabled=False),
    )


async def test_graphql_requires_auth_for_post_get_and_graphiql() -> None:
    app = build_webapi_application(_resources(), _config())

    async with TestClient(TestServer(app)) as client:
        post_resp = await client.post("/graphql", json={"query": "{ applications { appName } }"})
        bad_resp = await client.post(
            "/graphql",
            json={"query": "{ applications { appName } }"},
            headers={"Authorization": "Bearer wrong"},
        )
        get_resp = await client.get("/graphql?query={__typename}")
        graphiql_resp = await client.get("/graphql", headers={"Accept": "text/html"})

    assert post_resp.status == 401
    assert bad_resp.status == 401
    assert get_resp.status == 401
    assert graphiql_resp.status == 401


async def test_graphql_auth_can_be_disabled_explicitly() -> None:
    app = build_webapi_application(
        _resources(),
        _config(auth_token=None, graphql=GraphQLConfig(auth_required=False)),
    )

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/graphql", json={"query": "{ applications { appName } }"})
        data = await resp.json()

    assert resp.status == 200
    assert data["data"]["applications"] == []


async def test_graphql_good_token_allows_normal_post_query() -> None:
    app = build_webapi_application(_resources(), _config())

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/graphql",
            json={"query": "{ applications { appName } }"},
            headers={"Authorization": "Bearer good-token"},
        )
        data = await resp.json()

    assert resp.status == 200
    assert data["data"]["applications"] == []


async def test_graphql_logs_query_requires_auth() -> None:
    app = build_webapi_application(_resources(), _config())

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/graphql", json={"query": "{ logs { count } }"})

    assert resp.status == 401


async def test_graphql_get_graphiql_and_introspection_disabled_by_default() -> None:
    app = build_webapi_application(_resources(), _config())
    headers = {"Authorization": "Bearer good-token"}

    async with TestClient(TestServer(app)) as client:
        get_resp = await client.get("/graphql?query={__typename}", headers=headers)
        graphiql_resp = await client.get("/graphql", headers={**headers, "Accept": "text/html"})
        introspection_resp = await client.post(
            "/graphql",
            json={"query": "{ __schema { queryType { name } } }"},
            headers=headers,
        )
        introspection_text = await introspection_resp.text()

    assert get_resp.status in (400, 405)
    assert graphiql_resp.status == 404
    assert introspection_resp.status == 400
    assert "introspection" in introspection_text


async def test_graphql_query_limits_reject_before_resolver_execution() -> None:
    get_apps = AsyncMock(return_value={})
    app = build_webapi_application(
        _resources(get_apps=get_apps),
        _config(graphql=GraphQLConfig(max_aliases=0)),
    )

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/graphql",
            json={"query": "{ a: applications { appName } b: applications { appName } }"},
            headers={"Authorization": "Bearer good-token"},
        )
        response_text = await resp.text()

    assert resp.status == 400
    assert "alias limit" in response_text
    get_apps.assert_not_called()


async def test_graphql_depth_limit_rejects_before_resolver_execution() -> None:
    get_apps = AsyncMock(return_value={})
    app = build_webapi_application(
        _resources(get_apps=get_apps),
        _config(graphql=GraphQLConfig(max_depth=1)),
    )

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/graphql",
            json={"query": "{ applications { appName } }"},
            headers={"Authorization": "Bearer good-token"},
        )
        response_text = await resp.text()

    assert resp.status == 400
    assert "depth limit" in response_text
    get_apps.assert_not_called()


async def test_graphql_field_limit_rejects_before_resolver_execution() -> None:
    get_apps = AsyncMock(return_value={})
    app = build_webapi_application(
        _resources(get_apps=get_apps),
        _config(graphql=GraphQLConfig(max_fields=1)),
    )

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/graphql",
            json={"query": "{ applications { appName } }"},
            headers={"Authorization": "Bearer good-token"},
        )
        response_text = await resp.text()

    assert resp.status == 400
    assert "field limit" in response_text
    get_apps.assert_not_called()


async def test_graphql_shutdown_requires_config_and_confirmation() -> None:
    calls = {"count": 0}

    def shutdown() -> None:
        calls["count"] += 1

    disabled_app = build_webapi_application(_resources(shutdown=shutdown), _config())
    enabled_app = build_webapi_application(
        _resources(shutdown=shutdown),
        _config(graphql=GraphQLConfig(enable_shutdown_mutation=True)),
    )
    headers = {"Authorization": "Bearer good-token"}

    async with TestClient(TestServer(disabled_app)) as client:
        disabled_resp = await client.post(
            "/graphql",
            json={"query": "mutation { shutdown(confirm: true) { success message } }"},
            headers=headers,
        )
        disabled_body = await disabled_resp.json()

    async with TestClient(TestServer(enabled_app)) as client:
        unconfirmed_resp = await client.post(
            "/graphql",
            json={"query": "mutation { shutdown(confirm: false) { success message } }"},
            headers=headers,
        )
        confirmed_resp = await client.post(
            "/graphql",
            json={"query": "mutation { shutdown(confirm: true) { success message } }"},
            headers=headers,
        )
        unconfirmed_body = await unconfirmed_resp.json()
        confirmed_body = await confirmed_resp.json()

    assert disabled_body["data"]["shutdown"]["success"] is False
    assert "disabled" in disabled_body["data"]["shutdown"]["message"].lower()
    assert unconfirmed_body["data"]["shutdown"]["success"] is False
    assert "confirm" in unconfirmed_body["data"]["shutdown"]["message"].lower()
    assert confirmed_body["data"]["shutdown"]["success"] is True
    assert calls["count"] == 1


async def test_cross_origin_graphql_request_denied_by_default() -> None:
    calls = {"count": 0}

    def shutdown() -> None:
        calls["count"] += 1

    app = build_webapi_application(
        _resources(shutdown=shutdown),
        _config(graphql=GraphQLConfig(enable_shutdown_mutation=True)),
    )

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/graphql",
            json={"query": "mutation { shutdown(confirm: true) { success message } }"},
            headers={
                "Authorization": "Bearer good-token",
                "Origin": "https://attacker.example",
            },
        )

    assert resp.status == 403
    assert calls["count"] == 0


async def test_same_origin_graphql_request_allowed_without_cors_config() -> None:
    app = build_webapi_application(
        _resources(),
        _config(auth_token=None, graphql=GraphQLConfig(auth_required=False)),
    )

    async with TestClient(TestServer(app)) as client:
        origin = str(client.make_url("/")).rstrip("/")
        resp = await client.post(
            "/graphql",
            json={"query": "{ applications { appName } }"},
            headers={"Origin": origin},
        )

    assert resp.status == 200
    assert resp.headers["Access-Control-Allow-Origin"] == origin


async def test_forwarded_same_origin_graphql_request_allowed() -> None:
    app = build_webapi_application(
        _resources(),
        _config(auth_token=None, graphql=GraphQLConfig(auth_required=False)),
    )

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/graphql",
            json={"query": "{ applications { appName } }"},
            headers={
                "Host": "domovoy.example.com",
                "Origin": "https://domovoy.example.com",
                "X-Forwarded-Proto": "https",
            },
        )

    assert resp.status == 200
    assert resp.headers["Access-Control-Allow-Origin"] == "https://domovoy.example.com"
