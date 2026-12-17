from __future__ import annotations

import json
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict

from domovoy.core.configuration import GraphQLConfig, WebApiConfig, WebhooksConfig
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.core.services.webapi import build_webapi_application
from domovoy.plugins.callbacks.webhook_data import WebhookRawResponse


def _build_webhook_app(
    invoke_webhook: AsyncMock | None = None,
    config: WebApiConfig | None = None,
):
    """Build the production web API app with only webhooks enabled."""
    resources = DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
        invoke_webhook=invoke_webhook,
    )
    return build_webapi_application(
        resources,
        config or WebApiConfig(
            graphql=GraphQLConfig(enabled=False),
            webhooks=WebhooksConfig(auth_required=False),
        ),
    )


class TestWebhookHttpEndpoint:
    """E2E tests for the webhook HTTP route handler."""

    async def test_webhook_requires_auth_by_default(self):
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webhook_app(
            invoke,
            config=WebApiConfig(graphql=GraphQLConfig(enabled=False), auth_token="good-token"),
        )

        async with TestClient(TestServer(app)) as client:
            missing = await client.post(
                "/apps/my_app/notify",
                json={"msg": "hello", "priority": 1},
            )
            good = await client.post(
                "/apps/my_app/notify",
                json={"msg": "hello", "priority": 1},
                headers={"Authorization": "Bearer good-token"},
            )

        assert missing.status == 401
        assert good.status == 204

    async def test_post_valid_body_returns_204(self):
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webhook_app(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/notify",
                json={"msg": "hello", "priority": 1},
            )

        assert resp.status == 204
        invoke.assert_called_once()
        args = invoke.call_args
        assert args[0][0] == "my_app"
        assert args[0][1] == "notify"
        assert args[0][2] == json.dumps({"msg": "hello", "priority": 1}).encode()

    async def test_post_returns_200_with_json_body(self):
        response_body = json.dumps({"echo": "hello", "status": "ok"})
        invoke = AsyncMock(return_value=(200, response_body))
        app = _build_webhook_app(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/echo",
                json={"msg": "hello", "priority": 1},
            )
            assert resp.status == 200
            data = await resp.json()
            assert data["echo"] == "hello"
            assert data["status"] == "ok"

    async def test_not_found_returns_404(self):
        error_body = json.dumps({"error": "Webhook target not found"})
        invoke = AsyncMock(return_value=(404, error_body))
        app = _build_webhook_app(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/unknown/path",
                json={},
            )
            assert resp.status == 404
            data = await resp.json()
            assert "error" in data

    async def test_bad_body_returns_400(self):
        error_body = json.dumps({"error": "Invalid webhook body"})
        invoke = AsyncMock(return_value=(400, error_body))
        app = _build_webhook_app(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/notify",
                json={"msg": "hello"},  # missing priority
            )
            assert resp.status == 400
            data = await resp.json()
            assert "error" in data

    async def test_callback_error_returns_500(self):
        error_body = json.dumps({"error": "Callback error: RuntimeError"})
        invoke = AsyncMock(return_value=(500, error_body))
        app = _build_webhook_app(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/fail",
                json={"msg": "test", "priority": 0},
            )
            assert resp.status == 500
            data = await resp.json()
            assert "error" in data

    async def test_no_invoke_webhook_configured_returns_503(self):
        app = _build_webhook_app(invoke_webhook=None)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/notify",
                json={},
            )
            assert resp.status == 503
            data = await resp.json()
            assert "not configured" in data["error"].lower()

    async def test_invalid_webhook_path_returns_generic_400_without_invoking(self):
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webhook_app(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/safe..no",
                json={},
            )
            assert resp.status == 400
            data = await resp.json()
            assert data["error"] == "Invalid webhook request"

        invoke.assert_not_called()

    async def test_nested_webhook_path(self):
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webhook_app(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/v1/notifications/email",
                json={"msg": "test", "priority": 0},
            )

        assert resp.status == 204
        args = invoke.call_args
        assert args[0][1] == "v1/notifications/email"

    async def test_query_params_forwarded(self):
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webhook_app(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/notify?source=test&urgent=true",
                json={"msg": "test", "priority": 0},
            )

        assert resp.status == 204
        args = invoke.call_args
        query = args[0][4]
        assert query["source"] == "test"
        assert query["urgent"] == "true"

    async def test_duplicate_query_params_preserved(self):
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webhook_app(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/notify?tag=a&tag=b",
                json={"msg": "test", "priority": 0},
            )

        assert resp.status == 204
        query = invoke.call_args[0][4]
        assert query.getall("tag") == ["a", "b"]

    async def test_headers_forwarded(self):
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webhook_app(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/notify",
                json={"msg": "test", "priority": 0},
                headers={"X-Custom-Header": "my-value"},
            )

        assert resp.status == 204
        args = invoke.call_args
        headers = args[0][3]
        assert headers["X-Custom-Header"] == "my-value"

    async def test_duplicate_headers_preserved_case_insensitively(self):
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webhook_app(invoke)
        headers = CIMultiDict([("X-Dupe", "one"), ("X-Dupe", "two")])

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/notify",
                data=b"payload",
                headers=headers,
            )

        assert resp.status == 204
        forwarded_headers = invoke.call_args[0][3]
        assert forwarded_headers.getall("x-dupe") == ["one", "two"]

    async def test_binary_body_forwarded_losslessly(self):
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webhook_app(invoke)
        payload = b"\x00\xffbinary"

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/notify",
                data=payload,
            )

        assert resp.status == 204
        assert invoke.call_args[0][2] == payload

    async def test_app_not_running_returns_503(self):
        error_body = json.dumps({"error": "Webhook target is not available"})
        invoke = AsyncMock(return_value=(503, error_body))
        app = _build_webhook_app(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/notify",
                json={"msg": "test", "priority": 0},
            )
            assert resp.status == 503
            data = await resp.json()
            assert data["error"] == "Webhook target is not available"

    async def test_post_returns_raw_bytes_with_custom_content_type(self):
        raw_resp = WebhookRawResponse(body=b"\x89PNG\r\n\x1a\n fake", content_type="image/png")
        invoke = AsyncMock(return_value=(200, raw_resp))
        app = _build_webhook_app(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/generate",
                json={"prompt": "cat"},
            )
            assert resp.status == 200
            assert resp.content_type == "image/png"
            body = await resp.read()
            assert body == b"\x89PNG\r\n\x1a\n fake"

    async def test_oversized_body_returns_413(self):
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webhook_app(
            invoke,
            config=WebApiConfig(
                graphql=GraphQLConfig(enabled=False),
                webhooks=WebhooksConfig(auth_required=False, client_max_size=32),
            ),
        )

        async with TestClient(TestServer(app)) as client:
            below = await client.post("/apps/my_app/notify", data=b"x" * 16)
            above = await client.post("/apps/my_app/notify", data=b"x" * 64)

        assert below.status == 204
        assert above.status == 413
