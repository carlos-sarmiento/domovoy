"""Tests for Non-JSON webhook bodies (form, text, raw) and GET support.

Covers:
- Unit tests for FormBody, PlainTextBody, RawBody, EmptyBody parsing in invoke_webhook
- Content-type mismatch returns 415 (not 500)
- GET webhooks reach callbacks with query params; disallow POST on GET-only webhooks
- methods= validation normalises and sanitises the allowed-methods list
- Existing JSON (WebhookBody) path unchanged
- Composition with HMAC auth: auth runs on raw bytes before body parse
- E2E via aiohttp TestClient: GET route registered alongside POST

Note: add_webhook_callback stores callbacks as-is and calls them as
``callback(body, webhook_data)`` with two positional args. Test callbacks
registered via add_webhook_callback directly must accept both.  Callbacks
registered via listen_webhook get an adapted_callback wrapper that handles
flexible parameter dispatch.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import urllib.parse
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict
from serde import deserialize

from domovoy.core.app_infra import AppStatus
from domovoy.core.configuration import GraphQLConfig, WebApiConfig, WebhooksConfig
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.core.services.webapi import build_webapi_application
from domovoy.plugins.callbacks.webhook_auth import HmacSha256
from domovoy.plugins.callbacks.webhook_data import (
    EmptyBody,
    FormBody,
    PlainTextBody,
    RawBody,
    WebhookBody,
    WebhookData,
)

from tests.helpers import build_app_wrapper


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_callback_register() -> CallbackRegister:
    event_listener = MagicMock()
    resources = DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
    )
    with patch("domovoy.core.services.callback_register.get_main_config") as mock_config:
        mock_config.return_value.timezone = "UTC"
        return CallbackRegister(resources, event_listener)


def _make_wrapper(*, status: AppStatus = AppStatus.RUNNING):
    return build_app_wrapper(status=status)


def _build_webapi(
    invoke_webhook: AsyncMock | None = None,
    webhook_has_own_auth: MagicMock | None = None,
    config: WebApiConfig | None = None,
):
    resources = DomovoyServiceResources(
        start_dependent_apps_callback=AsyncMock(),
        stop_dependent_apps_callback=AsyncMock(),
        get_all_apps_by_name=AsyncMock(return_value={}),
        invoke_webhook=invoke_webhook,
        webhook_has_own_auth=webhook_has_own_auth,
    )
    return build_webapi_application(
        resources,
        config
        or WebApiConfig(
            graphql=GraphQLConfig(enabled=False),
            webhooks=WebhooksConfig(auth_required=False),
        ),
    )


def _sign(secret: str, body: bytes, prefix: str = "sha256=") -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"{prefix}{digest}"


@deserialize
@dataclass(frozen=True)
class SmsPayload(FormBody):
    From: str
    Body: str


@deserialize
@dataclass(frozen=True)
class SampleJsonBody(WebhookBody):
    msg: str


@deserialize
@dataclass(frozen=True)
class TagsPayload(FormBody):
    name: str
    tags: list[str]


# ---------------------------------------------------------------------------
# FormBody parsing
# ---------------------------------------------------------------------------


class TestFormBodyParsing:
    """invoke_webhook parses application/x-www-form-urlencoded into FormBody subclasses."""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_form_body_happy_path(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: SmsPayload, data: WebhookData):
            received["body"] = body
            received["data"] = data
            done.set()

        register.add_webhook_callback(wrapper, cb, "sms", SmsPayload, returns_response=False)

        form_body = urllib.parse.urlencode({"From": "+1234567890", "Body": "Hello World"}).encode()
        status, _ = await register.invoke_webhook(
            "test_app",
            "sms",
            form_body,
            {"Content-Type": "application/x-www-form-urlencoded"},
            {},
        )

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)
        body = received["body"]
        assert isinstance(body, SmsPayload)
        assert body.From == "+1234567890"
        assert body.Body == "Hello World"

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_form_body_repeated_keys_aggregate_into_list(self, mock_config):
        """Repeated form keys (tags=a&tags=b) must populate a list
        field instead of collapsing to the last value."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: TagsPayload, data: WebhookData):
            received["body"] = body
            done.set()

        register.add_webhook_callback(wrapper, cb, "tags", TagsPayload, returns_response=False)

        # Two values for 'tags' — previously last-wins dropped "a".
        form_body = b"name=alarm&tags=a&tags=b"
        status, _ = await register.invoke_webhook(
            "test_app",
            "tags",
            form_body,
            {"Content-Type": "application/x-www-form-urlencoded"},
            {},
        )

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)
        body = received["body"]
        assert isinstance(body, TagsPayload)
        assert body.name == "alarm"
        assert body.tags == ["a", "b"]

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_form_body_wrong_content_type_returns_415(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: SmsPayload, data: WebhookData):
            pass

        register.add_webhook_callback(wrapper, cb, "sms", SmsPayload, returns_response=False)

        # JSON content-type with form body type → 415
        status, body_str = await register.invoke_webhook(
            "test_app",
            "sms",
            json.dumps({"From": "+1", "Body": "hi"}).encode(),
            {"Content-Type": "application/json"},
            {},
        )

        assert status == 415
        assert json.loads(body_str)["error"] == "Unsupported media type"  # pyright: ignore[reportArgumentType]

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_form_body_no_content_type_header_parses_ok(self, mock_config):
        """No Content-Type header → no content-type validation → parse attempt proceeds."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: SmsPayload, data: WebhookData):
            received["body"] = body
            done.set()

        register.add_webhook_callback(wrapper, cb, "sms", SmsPayload, returns_response=False)

        form_body = urllib.parse.urlencode({"From": "+1", "Body": "ok"}).encode()
        status, _ = await register.invoke_webhook("test_app", "sms", form_body, {}, {})

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert received["body"].From == "+1"

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_form_body_missing_required_field_returns_400(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: SmsPayload, data: WebhookData):
            pass

        register.add_webhook_callback(wrapper, cb, "sms", SmsPayload, returns_response=False)

        # Missing "Body" field
        form_body = urllib.parse.urlencode({"From": "+1"}).encode()
        status, body_str = await register.invoke_webhook(
            "test_app",
            "sms",
            form_body,
            {"Content-Type": "application/x-www-form-urlencoded"},
            {},
        )

        assert status == 400
        assert json.loads(body_str)["error"] == "Invalid webhook body"  # pyright: ignore[reportArgumentType]

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_form_body_content_type_with_charset_accepted(self, mock_config):
        """Content-Type with charset parameter should still be accepted."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        done = asyncio.Event()

        async def cb(body: SmsPayload, data: WebhookData):
            done.set()

        register.add_webhook_callback(wrapper, cb, "sms", SmsPayload, returns_response=False)

        form_body = urllib.parse.urlencode({"From": "+1", "Body": "hi"}).encode()
        status, _ = await register.invoke_webhook(
            "test_app",
            "sms",
            form_body,
            {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
            {},
        )

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)


# ---------------------------------------------------------------------------
# PlainTextBody parsing
# ---------------------------------------------------------------------------


class TestPlainTextBodyParsing:
    """invoke_webhook delivers text body as PlainTextBody."""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_plain_text_happy_path(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: PlainTextBody, data: WebhookData):
            received["body"] = body
            done.set()

        register.add_webhook_callback(wrapper, cb, "note", PlainTextBody, returns_response=False)

        status, _ = await register.invoke_webhook(
            "test_app",
            "note",
            b"Hello from ntfy",
            {"Content-Type": "text/plain"},
            {},
        )

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert isinstance(received["body"], PlainTextBody)
        assert received["body"].text == "Hello from ntfy"

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_plain_text_wrong_content_type_returns_415(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: PlainTextBody, data: WebhookData):
            pass

        register.add_webhook_callback(wrapper, cb, "note", PlainTextBody, returns_response=False)

        status, body_str = await register.invoke_webhook(
            "test_app",
            "note",
            b"hello",
            {"Content-Type": "application/json"},
            {},
        )

        assert status == 415
        assert json.loads(body_str)["error"] == "Unsupported media type"  # pyright: ignore[reportArgumentType]

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_plain_text_no_content_type_parses_ok(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: PlainTextBody, data: WebhookData):
            received["body"] = body
            done.set()

        register.add_webhook_callback(wrapper, cb, "note", PlainTextBody, returns_response=False)

        status, _ = await register.invoke_webhook("test_app", "note", b"bare text", {}, {})

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert received["body"].text == "bare text"

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_plain_text_subtype_accepted(self, mock_config):
        """text/plain; charset=utf-8 should be accepted (prefix match)."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        done = asyncio.Event()

        async def cb(body: PlainTextBody, data: WebhookData):
            done.set()

        register.add_webhook_callback(wrapper, cb, "note", PlainTextBody, returns_response=False)

        status, _ = await register.invoke_webhook(
            "test_app",
            "note",
            b"hi",
            {"Content-Type": "text/plain; charset=utf-8"},
            {},
        )

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_plain_text_body_text_attribute(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: PlainTextBody, data: WebhookData):
            received["body"] = body
            done.set()

        register.add_webhook_callback(wrapper, cb, "note", PlainTextBody, returns_response=False)

        await register.invoke_webhook("test_app", "note", b"specific text", {}, {})
        await asyncio.wait_for(done.wait(), timeout=1.0)

        assert received["body"].text == "specific text"
        assert repr(received["body"]) == "PlainTextBody(text='specific text')"


# ---------------------------------------------------------------------------
# RawBody parsing
# ---------------------------------------------------------------------------


class TestRawBodyParsing:
    """invoke_webhook delivers raw bytes as RawBody — no content-type check."""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_raw_body_delivers_bytes(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: RawBody, data: WebhookData):
            received["body"] = body
            done.set()

        register.add_webhook_callback(wrapper, cb, "upload", RawBody, returns_response=False)

        payload = b"\x89PNG\r\n\x1a\n binary_data"
        status, _ = await register.invoke_webhook(
            "test_app",
            "upload",
            payload,
            {"Content-Type": "image/png"},
            {},
        )

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert isinstance(received["body"], RawBody)
        assert received["body"].data == payload

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_raw_body_any_content_type_accepted(self, mock_config):
        """RawBody never validates content-type."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: RawBody, data: WebhookData):
            pass

        register.add_webhook_callback(wrapper, cb, "raw", RawBody, returns_response=False)

        for ct in ["application/octet-stream", "image/jpeg", "text/xml", ""]:
            status, _ = await register.invoke_webhook(
                "test_app", "raw", b"data", {"Content-Type": ct} if ct else {}, {}
            )
            assert status == 204, f"expected 204 for Content-Type={ct!r}"

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_raw_body_repr(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: RawBody, data: WebhookData):
            received["body"] = body
            done.set()

        register.add_webhook_callback(wrapper, cb, "raw", RawBody, returns_response=False)
        await register.invoke_webhook("test_app", "raw", b"abc", {}, {})
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert repr(received["body"]) == "RawBody(len=3)"


# ---------------------------------------------------------------------------
# EmptyBody parsing
# ---------------------------------------------------------------------------


class TestEmptyBodyParsing:
    """invoke_webhook skips body parsing for EmptyBody webhooks."""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_empty_body_skips_parsing(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: EmptyBody, data: WebhookData):
            received["body"] = body
            received["query"] = dict(data.query)
            done.set()

        register.add_webhook_callback(wrapper, cb, "motion", EmptyBody, returns_response=False)

        status, _ = await register.invoke_webhook(
            "test_app",
            "motion",
            b"",
            {},
            {"zone": "driveway", "cam": "front"},
        )

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert isinstance(received["body"], EmptyBody)
        assert received["query"]["zone"] == "driveway"
        assert received["query"]["cam"] == "front"

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_empty_body_with_non_json_payload_does_not_error(self, mock_config):
        """EmptyBody ignores garbage body bytes."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        done = asyncio.Event()

        async def cb(body: EmptyBody, data: WebhookData):
            done.set()

        register.add_webhook_callback(wrapper, cb, "signal", EmptyBody, returns_response=False)

        status, _ = await register.invoke_webhook(
            "test_app",
            "signal",
            b"\xff\xfe not json",
            {"Content-Type": "application/octet-stream"},
            {},
        )

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)


# ---------------------------------------------------------------------------
# GET method support
# ---------------------------------------------------------------------------


class TestGetMethodSupport:
    """GET webhooks reach callbacks; POST is rejected when not in allowed_methods."""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_get_method_reaches_callback(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: EmptyBody, data: WebhookData):
            received["query"] = dict(data.query)
            done.set()

        register.add_webhook_callback(wrapper, cb, "cam/motion", EmptyBody, returns_response=False, methods=["GET"])

        status, _ = await register.invoke_webhook(
            "test_app",
            "cam/motion",
            b"",
            {},
            {"zone": "driveway"},
            method="GET",
        )

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert received["query"]["zone"] == "driveway"

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_get_only_webhook_rejects_post(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: EmptyBody, data: WebhookData):
            pass

        register.add_webhook_callback(wrapper, cb, "cam/motion", EmptyBody, returns_response=False, methods=["GET"])

        status, body_str = await register.invoke_webhook(
            "test_app",
            "cam/motion",
            b"",
            {},
            {},
            method="POST",
        )

        assert status == 405
        assert json.loads(body_str)["error"] == "Method not allowed"  # pyright: ignore[reportArgumentType]

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_post_default_webhook_rejects_get(self, mock_config):
        """Default (POST-only) webhook rejects GET with 405."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: EmptyBody, data: WebhookData):
            pass

        register.add_webhook_callback(
            wrapper,
            cb,
            "signal",
            EmptyBody,
            returns_response=False,
            # methods=None → defaults to ["POST"]
        )

        status, body_str = await register.invoke_webhook("test_app", "signal", b"", {}, {}, method="GET")

        assert status == 405

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_get_and_post_accepted_on_combined_webhook(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        call_count = []
        done = asyncio.Event()

        async def cb(body: EmptyBody, data: WebhookData):
            call_count.append(1)
            if len(call_count) >= 2:
                done.set()

        register.add_webhook_callback(wrapper, cb, "dual", EmptyBody, returns_response=False, methods=["GET", "POST"])

        status_get, _ = await register.invoke_webhook("test_app", "dual", b"", {}, {}, method="GET")
        status_post, _ = await register.invoke_webhook("test_app", "dual", b"", {}, {}, method="POST")

        assert status_get == 204
        assert status_post == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert len(call_count) == 2

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_method_check_is_case_insensitive(self, mock_config):
        """Method strings are normalised to upper-case."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        done = asyncio.Event()

        async def cb(body: EmptyBody, data: WebhookData):
            done.set()

        register.add_webhook_callback(wrapper, cb, "x", EmptyBody, returns_response=False, methods=["get"])

        status, _ = await register.invoke_webhook("test_app", "x", b"", {}, {}, method="GET")
        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_unknown_method_in_list_is_ignored_not_registered(self, mock_config):
        """Unsupported method strings are stripped; remaining valid methods still work."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        done = asyncio.Event()

        async def cb(body: EmptyBody, data: WebhookData):
            done.set()

        callback_id = register.add_webhook_callback(
            wrapper, cb, "x", EmptyBody, returns_response=False, methods=["GET", "TRACE", "CONNECT"]
        )

        reg = wrapper.webhook_callbacks[callback_id]
        # TRACE and CONNECT are not in _SUPPORTED_METHODS; only GET survives
        assert reg.allowed_methods == ["GET"]

        status, _ = await register.invoke_webhook("test_app", "x", b"", {}, {}, method="GET")
        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)

    def test_default_methods_is_post_only(self):
        """add_webhook_callback with no methods= defaults to POST."""
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: EmptyBody, data: WebhookData):
            pass

        callback_id = register.add_webhook_callback(wrapper, cb, "x", EmptyBody, returns_response=False)
        reg = wrapper.webhook_callbacks[callback_id]
        assert reg.allowed_methods == ["POST"]

    def test_empty_methods_list_falls_back_to_post(self):
        """An empty methods list after stripping unsupported methods falls back to POST."""
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: EmptyBody, data: WebhookData):
            pass

        callback_id = register.add_webhook_callback(
            wrapper, cb, "x", EmptyBody, returns_response=False, methods=["TRACE"]
        )
        reg = wrapper.webhook_callbacks[callback_id]
        assert reg.allowed_methods == ["POST"]


# ---------------------------------------------------------------------------
# Composition with HMAC auth
# ---------------------------------------------------------------------------


class TestHmacAuthWithFormBody:
    """HMAC auth must verify raw bytes *before* form-body parsing (HMAC auth + body types composition)."""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_hmac_verified_before_form_parse(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        done = asyncio.Event()

        async def cb(body: SmsPayload, data: WebhookData):
            done.set()

        register.add_webhook_callback(
            wrapper,
            cb,
            "sms",
            SmsPayload,
            returns_response=False,
            auth_policy=HmacSha256(secret="secret123"),
        )

        form_body = urllib.parse.urlencode({"From": "+1", "Body": "hi"}).encode()
        sig = _sign("secret123", form_body)

        status, _ = await register.invoke_webhook(
            "test_app",
            "sms",
            form_body,
            {"Content-Type": "application/x-www-form-urlencoded", "X-Hub-Signature-256": sig},
            {},
        )

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_hmac_bad_sig_returns_401_before_form_parse(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        invoked = []

        async def cb(body: SmsPayload, data: WebhookData):
            invoked.append(True)

        register.add_webhook_callback(
            wrapper,
            cb,
            "sms",
            SmsPayload,
            returns_response=False,
            auth_policy=HmacSha256(secret="secret123"),
        )

        form_body = urllib.parse.urlencode({"From": "+1", "Body": "tampered"}).encode()
        bad_sig = "sha256=" + "a" * 64

        status, body_str = await register.invoke_webhook(
            "test_app",
            "sms",
            form_body,
            {"Content-Type": "application/x-www-form-urlencoded", "X-Hub-Signature-256": bad_sig},
            {},
        )

        assert status == 401
        assert not invoked  # callback must not have been called

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_get_with_hmac_query_token_composition(self, mock_config):
        """GET + QueryToken auth: query param checked before body parse (no body)."""
        from domovoy.plugins.callbacks.webhook_auth import QueryToken

        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        done = asyncio.Event()

        async def cb(body: EmptyBody, data: WebhookData):
            done.set()

        register.add_webhook_callback(
            wrapper,
            cb,
            "cam",
            EmptyBody,
            returns_response=False,
            auth_policy=QueryToken("token", "mysecret"),
            methods=["GET"],
        )

        status, _ = await register.invoke_webhook(
            "test_app",
            "cam",
            b"",
            {},
            {"token": "mysecret", "zone": "yard"},
            method="GET",
        )

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_get_with_bad_query_token_returns_401(self, mock_config):
        from domovoy.plugins.callbacks.webhook_auth import QueryToken

        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: EmptyBody, data: WebhookData):
            pass

        register.add_webhook_callback(
            wrapper,
            cb,
            "cam",
            EmptyBody,
            returns_response=False,
            auth_policy=QueryToken("token", "mysecret"),
            methods=["GET"],
        )

        status, _ = await register.invoke_webhook(
            "test_app",
            "cam",
            b"",
            {},
            {"token": "wrong"},
            method="GET",
        )

        assert status == 401


# ---------------------------------------------------------------------------
# Existing JSON (WebhookBody) path unchanged
# ---------------------------------------------------------------------------


class TestJsonBodyUnchanged:
    """Existing WebhookBody JSON path is unaffected by body-type changes."""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_json_body_still_works(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: SampleJsonBody, data: WebhookData):
            received["body"] = body
            done.set()

        register.add_webhook_callback(wrapper, cb, "json_ep", SampleJsonBody, returns_response=False)

        status, _ = await register.invoke_webhook(
            "test_app",
            "json_ep",
            json.dumps({"msg": "hello"}).encode(),
            {"Content-Type": "application/json"},
            {},
        )

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert received["body"].msg == "hello"

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_bare_webhook_body_still_works(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        done = asyncio.Event()

        async def cb(body: WebhookBody, data: WebhookData):
            done.set()

        register.add_webhook_callback(wrapper, cb, "raw_ep", None, returns_response=False)

        status, _ = await register.invoke_webhook("test_app", "raw_ep", b"\x00\xffbinary", {}, {})

        assert status == 204
        await asyncio.wait_for(done.wait(), timeout=1.0)

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_json_body_invalid_json_returns_400(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body: SampleJsonBody, data: WebhookData):
            pass

        register.add_webhook_callback(wrapper, cb, "json_ep", SampleJsonBody, returns_response=False)

        status, body_str = await register.invoke_webhook(
            "test_app", "json_ep", b"not{{{json", {"Content-Type": "application/json"}, {}
        )

        assert status == 400


# ---------------------------------------------------------------------------
# E2E via webapi: GET route registered alongside POST
# ---------------------------------------------------------------------------


class TestGetRouteRegisteredInWebapi:
    """The webapi layer exposes GET /apps/{app}/{path} for GET-capable webhooks."""

    async def test_get_request_forwarded_to_invoke_webhook(self):
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webapi(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.get(
                "/apps/my_app/cam/motion?zone=driveway",
            )

        assert resp.status == 204
        call_args = invoke.call_args
        # method keyword arg should be "GET"
        assert call_args.kwargs.get("method") == "GET" or call_args[1].get("method") == "GET"

    async def test_get_request_query_params_forwarded(self):
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webapi(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.get(
                "/apps/cam_app/cam/motion?zone=driveway&cam=front",
            )

        assert resp.status == 204
        call_args = invoke.call_args
        query = call_args[0][4]
        assert query["zone"] == "driveway"
        assert query["cam"] == "front"

    async def test_post_still_works_unchanged(self):
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webapi(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/apps/my_app/notify",
                json={"msg": "hello"},
            )

        assert resp.status == 204
        call_args = invoke.call_args
        assert call_args.kwargs.get("method") == "POST" or call_args[1].get("method") == "POST"

    async def test_get_passes_method_405_from_invoke(self):
        """invoke_webhook returning 405 surfaces correctly via the HTTP layer."""
        invoke = AsyncMock(return_value=(405, json.dumps({"error": "Method not allowed"})))
        app = _build_webapi(invoke)

        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/apps/my_app/post_only_webhook")
            assert resp.status == 405
            data = await resp.json()
            assert data["error"] == "Method not allowed"

    async def test_get_with_auth_required_enforces_bearer(self):
        """Global bearer gate applies to GET requests too."""
        invoke = AsyncMock(return_value=(204, ""))
        app = _build_webapi(
            invoke,
            config=WebApiConfig(
                graphql=GraphQLConfig(enabled=False),
                auth_token="good-token",
            ),
        )

        async with TestClient(TestServer(app)) as client:
            no_auth = await client.get("/apps/my_app/cam")
            with_auth = await client.get(
                "/apps/my_app/cam",
                headers={"Authorization": "Bearer good-token"},
            )

        assert no_auth.status == 401
        assert with_auth.status == 204


# ---------------------------------------------------------------------------
# WebhookData.raw_body still intact for all body types
# ---------------------------------------------------------------------------


class TestRawBodyAccessAcrossBodyTypes:
    """WebhookData.raw_body must carry the original bytes regardless of body_type."""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_form_body_raw_body_intact(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: SmsPayload, data: WebhookData):
            received["raw"] = data.raw_body
            done.set()

        register.add_webhook_callback(wrapper, cb, "sms", SmsPayload, returns_response=False)

        form_body = urllib.parse.urlencode({"From": "+1", "Body": "raw-check"}).encode()
        await register.invoke_webhook(
            "test_app", "sms", form_body, {"Content-Type": "application/x-www-form-urlencoded"}, {}
        )
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert received["raw"] == form_body

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_plain_text_body_raw_body_intact(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: PlainTextBody, data: WebhookData):
            received["raw"] = data.raw_body
            done.set()

        register.add_webhook_callback(wrapper, cb, "note", PlainTextBody, returns_response=False)

        await register.invoke_webhook("test_app", "note", b"the-text", {}, {})
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert received["raw"] == b"the-text"

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_empty_body_get_raw_body_is_empty(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = {}
        done = asyncio.Event()

        async def cb(body: EmptyBody, data: WebhookData):
            received["raw"] = data.raw_body
            done.set()

        register.add_webhook_callback(wrapper, cb, "cam", EmptyBody, returns_response=False, methods=["GET"])

        await register.invoke_webhook("test_app", "cam", b"", {}, {}, method="GET")
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert received["raw"] == b""
