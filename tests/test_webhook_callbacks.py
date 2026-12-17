from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from multidict import CIMultiDict, MultiDict
from serde import deserialize

from domovoy.core.app_infra import AppStatus, AppWrapper
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.plugins.callbacks.webhook_data import WebhookBody, WebhookData, WebhookRawResponse

# Re-use the shared builder (avoid duplicated AppWrapper construction
# that drifts when AppWrapper's signature changes).
from tests.helpers import build_app_wrapper


@deserialize
@dataclass(frozen=True)
class SampleBody(WebhookBody):
    msg: str
    priority: int
    channel: str | None = None


def _make_callback_register() -> tuple[CallbackRegister, MagicMock]:
    """Create a CallbackRegister with mocked dependencies."""
    event_listener = MagicMock()
    resources = DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
    )
    with patch("domovoy.core.services.callback_register.get_main_config") as mock_config:
        mock_config.return_value.timezone = "UTC"
        register = CallbackRegister(resources, event_listener)
    return register, event_listener


def _make_wrapper(*, status: AppStatus = AppStatus.RUNNING) -> AppWrapper:
    """Thin shim — delegates to the shared helper."""
    return build_app_wrapper(status=status)


class TestAddWebhookCallback:
    """Tests for registering webhook callbacks."""

    def test_adds_callback_to_wrapper(self):
        register, _ = _make_callback_register()
        wrapper = _make_wrapper(status=AppStatus.INITIALIZING)

        async def cb(body: SampleBody, data: WebhookData):
            pass

        callback_id = register.add_webhook_callback(
            wrapper,
            cb,
            "notify",
            SampleBody,
            returns_response=False,
        )

        assert callback_id.startswith("webhook-")
        assert callback_id in wrapper.webhook_callbacks
        reg = wrapper.webhook_callbacks[callback_id]
        assert reg.webhook_path == "notify"
        assert reg.body_type is SampleBody
        assert reg.returns_response is False
        assert reg.is_registered is False

    def test_registers_immediately_when_app_running(self):
        register, _ = _make_callback_register()
        wrapper = _make_wrapper(status=AppStatus.RUNNING)

        async def cb(body: SampleBody, data: WebhookData):
            pass

        callback_id = register.add_webhook_callback(
            wrapper,
            cb,
            "notify",
            SampleBody,
            returns_response=False,
        )

        reg = wrapper.webhook_callbacks[callback_id]
        assert reg.is_registered is True

    def test_returns_response_flag_stored(self):
        register, _ = _make_callback_register()
        wrapper = _make_wrapper(status=AppStatus.INITIALIZING)

        async def cb(body: SampleBody, data: WebhookData):
            return {"ok": True}

        callback_id = register.add_webhook_callback(
            wrapper,
            cb,
            "respond",
            SampleBody,
            returns_response=True,
        )

        reg = wrapper.webhook_callbacks[callback_id]
        assert reg.returns_response is True


class TestCancelWebhookCallback:
    """Tests for cancelling webhook callbacks."""

    def test_cancel_removes_path_mapping(self):
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: SampleBody, data: WebhookData):
            pass

        callback_id = register.add_webhook_callback(
            wrapper,
            cb,
            "notify",
            SampleBody,
            returns_response=False,
        )

        register.cancel_callback(wrapper, callback_id)
        assert callback_id not in wrapper.webhook_callbacks

    def test_cancel_all_clears_webhooks(self):
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: SampleBody, data: WebhookData):
            pass

        register.add_webhook_callback(wrapper, cb, "a", SampleBody, returns_response=False)
        register.add_webhook_callback(wrapper, cb, "b", SampleBody, returns_response=False)

        assert len(wrapper.webhook_callbacks) == 2

        register.cancel_all_callbacks(wrapper)
        assert len(wrapper.webhook_callbacks) == 0


class TestInvokeWebhook:
    """Tests for invoke_webhook dispatch and body parsing."""

    async def test_not_found_returns_404(self):
        register, _ = _make_callback_register()

        status, body = await register.invoke_webhook(
            "unknown_app",
            "unknown_path",
            "{}",
            {},
            {},
        )

        assert status == 404
        assert json.loads(body)["error"] == "Webhook target not found"  # pyright: ignore[reportArgumentType] -- body is str in error paths; invoke_webhook return type is str | WebhookRawResponse

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_valid_body_invokes_callback(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        received = {}
        done = asyncio.Event()

        async def cb(body: SampleBody, data: WebhookData):
            received["body"] = body
            received["data"] = data
            done.set()

        register.add_webhook_callback(wrapper, cb, "notify", SampleBody, returns_response=False)

        raw = json.dumps({"msg": "hello", "priority": 1})
        status, _body = await register.invoke_webhook(
            "test_app",
            "notify",
            raw,
            {"X-Test": "1"},
            {"q": "v"},
        )

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)

        assert isinstance(received["body"], SampleBody)
        assert received["body"].msg == "hello"
        assert received["body"].priority == 1
        assert received["body"].channel is None
        assert received["data"].path == "notify"

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_extra_fields_dropped(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: SampleBody, data: WebhookData):
            received["body"] = body
            done.set()

        register.add_webhook_callback(wrapper, cb, "notify", SampleBody, returns_response=False)

        raw = json.dumps({"msg": "hi", "priority": 2, "extra_field": "dropped"})
        status, _ = await register.invoke_webhook("test_app", "notify", raw, {}, {})

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert received["body"].msg == "hi"
        assert not hasattr(received["body"], "extra_field")

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_no_body_type_receives_binary_raw_body_and_multi_values(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(_body: WebhookBody, data: WebhookData):
            received["data"] = data
            done.set()

        register.add_webhook_callback(wrapper, cb, "binary", None, returns_response=False)
        headers = CIMultiDict([("X-Dupe", "one"), ("X-Dupe", "two")])
        query = MultiDict([("tag", "a"), ("tag", "b")])

        status, _ = await register.invoke_webhook("test_app", "binary", b"\x00\xffnot-json", headers, query)

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)
        data = received["data"]
        assert data.raw_body == b"\x00\xffnot-json"
        assert data.headers.getall("x-dupe") == ["one", "two"]
        assert data.query.getall("tag") == ["a", "b"]

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_missing_required_field_returns_400(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: SampleBody, data: WebhookData):
            pass

        register.add_webhook_callback(wrapper, cb, "notify", SampleBody, returns_response=False)

        raw = json.dumps({"msg": "hello"})  # missing "priority"
        status, body = await register.invoke_webhook("test_app", "notify", raw, {}, {})

        assert status == 400
        assert json.loads(body)["error"] == "Invalid webhook body"  # pyright: ignore[reportArgumentType] -- body is str in error paths

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_invalid_json_returns_400(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: SampleBody, data: WebhookData):
            pass

        register.add_webhook_callback(wrapper, cb, "notify", SampleBody, returns_response=False)

        status, body = await register.invoke_webhook(
            "test_app",
            "notify",
            "not json{{{",
            {},
            {},
        )

        assert status == 400
        assert json.loads(body)["error"] == "Invalid webhook body"  # pyright: ignore[reportArgumentType] -- body is str in error paths

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_app_not_running_returns_503(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper(status=AppStatus.RUNNING)

        async def cb(body: SampleBody, data: WebhookData):
            pass

        register.add_webhook_callback(wrapper, cb, "notify", SampleBody, returns_response=False)

        # Change status after registration
        wrapper.status = AppStatus.TERMINATED

        raw = json.dumps({"msg": "hello", "priority": 1})
        status, body = await register.invoke_webhook("test_app", "notify", raw, {}, {})

        assert status == 503
        assert json.loads(body)["error"] == "Webhook target is not available"  # pyright: ignore[reportArgumentType] -- body is str in error paths

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_times_called_increments(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: SampleBody, data: WebhookData):
            pass

        callback_id = register.add_webhook_callback(
            wrapper,
            cb,
            "notify",
            SampleBody,
            returns_response=False,
        )

        raw = json.dumps({"msg": "a", "priority": 1})
        await register.invoke_webhook("test_app", "notify", raw, {}, {})
        await register.invoke_webhook("test_app", "notify", raw, {}, {})

        assert wrapper.webhook_callbacks[callback_id].times_called == 2


class TestInvokeWebhookResponseMode:
    """Tests for webhooks that return a response."""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_returns_json_response_200(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: SampleBody, data: WebhookData):
            return {"result": "ok", "echo": body.msg}

        register.add_webhook_callback(wrapper, cb, "echo", SampleBody, returns_response=True)

        raw = json.dumps({"msg": "ping", "priority": 0})
        status, response_body = await register.invoke_webhook("test_app", "echo", raw, {}, {})

        assert status == 200
        parsed = json.loads(response_body)  # pyright: ignore[reportArgumentType] -- response_body is str when serializable
        assert parsed["result"] == "ok"
        assert parsed["echo"] == "ping"

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_returns_none_gives_204(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: SampleBody, data: WebhookData):
            return None

        register.add_webhook_callback(wrapper, cb, "noop", SampleBody, returns_response=True)

        raw = json.dumps({"msg": "test", "priority": 0})
        status, body = await register.invoke_webhook("test_app", "noop", raw, {}, {})

        assert status == 204
        assert body == ""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_returns_raw_bytes_response(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: SampleBody, data: WebhookData):
            return WebhookRawResponse(body=b"\x89PNG fake image", content_type="image/png")

        register.add_webhook_callback(wrapper, cb, "image", SampleBody, returns_response=True)

        raw = json.dumps({"msg": "generate", "priority": 0})
        status, response_body = await register.invoke_webhook("test_app", "image", raw, {}, {})

        assert status == 200
        assert isinstance(response_body, WebhookRawResponse)
        assert response_body.body == b"\x89PNG fake image"
        assert response_body.content_type == "image/png"

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_callback_exception_returns_500(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: SampleBody, data: WebhookData):
            msg = "something broke"
            raise RuntimeError(msg)

        callback_id = register.add_webhook_callback(
            wrapper,
            cb,
            "fail",
            SampleBody,
            returns_response=True,
        )

        raw = json.dumps({"msg": "test", "priority": 0})
        status, body = await register.invoke_webhook("test_app", "fail", raw, {}, {})

        assert status == 500
        assert json.loads(body)["error"] == "Webhook callback failed"  # pyright: ignore[reportArgumentType] -- body is str in error paths
        assert "something broke" not in body  # pyright: ignore[reportOperatorIssue] -- body is str in error paths
        assert wrapper.webhook_callbacks[callback_id].last_error_datetime is not None

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_response_serialization_error_returns_generic_500(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: SampleBody, data: WebhookData):
            return {"bad": object()}

        register.add_webhook_callback(wrapper, cb, "bad-response", SampleBody, returns_response=True)

        raw = json.dumps({"msg": "test", "priority": 0})
        status, body = await register.invoke_webhook("test_app", "bad-response", raw, {}, {})

        assert status == 500
        assert json.loads(body)["error"] == "Webhook response serialization failed"  # pyright: ignore[reportArgumentType] -- body is str in error paths
        assert "object" not in body  # pyright: ignore[reportOperatorIssue] -- body is str in error paths


class TestInvokeWebhookFireAndForget:
    """Tests for fire-and-forget webhook behavior."""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_fire_and_forget_returns_204_immediately(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        started = asyncio.Event()
        gate = asyncio.Event()

        async def slow_cb(body: SampleBody, data: WebhookData):
            started.set()
            await gate.wait()

        register.add_webhook_callback(
            wrapper,
            slow_cb,
            "slow",
            SampleBody,
            returns_response=False,
        )

        raw = json.dumps({"msg": "test", "priority": 0})
        status, body = await register.invoke_webhook("test_app", "slow", raw, {}, {})

        # Should return immediately without waiting for callback
        assert status == 204
        assert body == ""

        # Callback should have started in the background
        await asyncio.wait_for(started.wait(), timeout=1.0)

        # Unblock the callback and let it finish to avoid pending task warnings.
        gate.set()
        await asyncio.sleep(0)

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_fire_and_forget_exception_logs_error(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register, _ = _make_callback_register()
        wrapper = _make_wrapper()

        async def failing_cb(body: SampleBody, data: WebhookData):
            msg = "bg error"
            raise RuntimeError(msg)

        callback_id = register.add_webhook_callback(
            wrapper,
            failing_cb,
            "fail",
            SampleBody,
            returns_response=False,
        )

        raw = json.dumps({"msg": "test", "priority": 0})
        status, _ = await register.invoke_webhook("test_app", "fail", raw, {}, {})

        assert status == 204

        # Poll for the error timestamp instead of a fixed sleep so the test is
        # both faster on success and more robust under CI load.
        async def wait_for_error() -> None:
            while wrapper.webhook_callbacks[callback_id].last_error_datetime is None:
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_for_error(), timeout=1.0)
        assert wrapper.webhook_callbacks[callback_id].last_error_datetime is not None


class TestWebhookRawResponse:
    def test_construct_raw_response(self):
        resp = WebhookRawResponse(body=b"hello", content_type="text/plain")
        assert resp.body == b"hello"
        assert resp.content_type == "text/plain"

    def test_raw_response_is_frozen(self):
        resp = WebhookRawResponse(body=b"data", content_type="image/png")
        with pytest.raises(AttributeError):
            resp.body = b"other"  # type: ignore[misc]
