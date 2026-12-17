"""Tests for webhook authentication policies.

Covers:
- Unit tests for BearerToken, QueryToken, HmacSha256 policy objects
  (good/bad/missing token/signature, SecretRef resolution, vault errors)
- Integration tests via CallbackRegister.invoke_webhook (auth runs before
  body deserialization; callback not invoked on auth failure)
- E2E tests via the full webapi layer (global gate bypass when per-webhook
  auth is present; global gate still enforced when no per-webhook auth)
- Constant-time comparison: ensure responses never leak the expected value
- Tampered-body detection for HMAC
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict
from serde import deserialize

from domovoy.core.app_infra import AppStatus
from domovoy.core.configuration import GraphQLConfig, WebApiConfig, WebhooksConfig
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.secrets.secret_ref import SecretRef
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.core.services.webapi import build_webapi_application
from domovoy.plugins.callbacks.webhook_auth import (
    BearerToken,
    HmacSha256,
    QueryToken,
    WebhookAuthPolicy,
    _ERR_CONFIG,
    _ERR_UNAUTHORIZED,
)
from domovoy.plugins.callbacks.webhook_data import WebhookBody

from tests.helpers import build_app_wrapper


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sign(secret: str, body: bytes, prefix: str = "sha256=") -> str:
    """Produce a valid HMAC-SHA-256 signature for ``body`` using ``secret``."""
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"{prefix}{digest}"


def _headers(**kv: str) -> CIMultiDict:
    return CIMultiDict(kv)


def _query(**kv: str) -> CIMultiDict:
    return CIMultiDict(kv)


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


@deserialize
@dataclass(frozen=True)
class SampleBody(WebhookBody):
    msg: str


# ---------------------------------------------------------------------------
# WebhookAuthPolicy abstract base
# ---------------------------------------------------------------------------


class TestWebhookAuthPolicyAbstractBase:
    def test_abstract_check_raises(self):
        policy = WebhookAuthPolicy()
        with pytest.raises(NotImplementedError):
            policy.check({}, {}, b"body", "path")


# ---------------------------------------------------------------------------
# BearerToken unit tests
# ---------------------------------------------------------------------------


class TestBearerToken:
    def test_valid_bearer_passes(self):
        policy = BearerToken("secret-token")
        result = policy.check(
            _headers(Authorization="Bearer secret-token"),
            _query(),
            b"body",
            "path",
        )
        assert result is None

    def test_wrong_token_returns_401(self):
        policy = BearerToken("secret-token")
        result = policy.check(
            _headers(Authorization="Bearer wrong-token"),
            _query(),
            b"body",
            "path",
        )
        assert result is not None
        status, body = result
        assert status == 401
        assert "Unauthorized" in body
        # Must not reveal expected value
        assert "secret-token" not in body

    def test_missing_auth_header_returns_401(self):
        policy = BearerToken("secret-token")
        result = policy.check(_headers(), _query(), b"body", "path")
        assert result is not None
        status, body = result
        assert status == 401

    def test_non_bearer_scheme_returns_401(self):
        policy = BearerToken("secret-token")
        result = policy.check(
            _headers(Authorization="Basic c2VjcmV0LXRva2Vu"),
            _query(),
            b"body",
            "path",
        )
        assert result is not None
        status, body = result
        assert status == 401

    def test_custom_header_name(self):
        policy = BearerToken("my-key", header="X-API-Key")
        result = policy.check(
            _headers(**{"X-API-Key": "my-key"}),
            _query(),
            b"body",
            "path",
        )
        assert result is None

    def test_custom_header_wrong_value_returns_401(self):
        policy = BearerToken("my-key", header="X-API-Key")
        result = policy.check(
            _headers(**{"X-API-Key": "bad-key"}),
            _query(),
            b"body",
            "path",
        )
        assert result is not None
        status, _ = result
        assert status == 401

    def test_custom_header_missing_returns_401(self):
        policy = BearerToken("my-key", header="X-API-Key")
        result = policy.check(_headers(), _query(), b"body", "path")
        assert result is not None
        status, _ = result
        assert status == 401

    def test_empty_token_returns_403(self):
        policy = BearerToken("")
        result = policy.check(
            _headers(Authorization="Bearer "),
            _query(),
            b"body",
            "path",
        )
        assert result is not None
        status, body = result
        assert status == 403

    def test_secret_ref_resolved_lazily(self):
        ref = MagicMock(spec=SecretRef)
        ref.value = "resolved-token"
        policy = BearerToken(ref)
        result = policy.check(
            _headers(Authorization="Bearer resolved-token"),
            _query(),
            b"body",
            "path",
        )
        assert result is None

    def test_secret_ref_rotation(self):
        ref = MagicMock(spec=SecretRef)
        policy = BearerToken(ref)

        # First request: old token
        ref.value = "old-token"
        assert policy.check(_headers(Authorization="Bearer old-token"), _query(), b"", "p") is None
        assert policy.check(_headers(Authorization="Bearer new-token"), _query(), b"", "p") is not None

        # After rotation: new token works, old doesn't
        ref.value = "new-token"
        assert policy.check(_headers(Authorization="Bearer new-token"), _query(), b"", "p") is None
        assert policy.check(_headers(Authorization="Bearer old-token"), _query(), b"", "p") is not None

    def test_secret_ref_vault_error_returns_403(self):
        ref = MagicMock(spec=SecretRef)
        type(ref).value = property(lambda _: (_ for _ in ()).throw(RuntimeError("vault unavailable")))
        policy = BearerToken(ref)
        result = policy.check(
            _headers(Authorization="Bearer anything"),
            _query(),
            b"body",
            "path",
        )
        assert result is not None
        status, body = result
        assert status == 403
        assert "configuration error" in body.lower()

    def test_error_body_is_valid_json(self):
        policy = BearerToken("tok")
        result = policy.check(_headers(), _query(), b"", "p")
        assert result is not None
        _, body = result
        parsed = json.loads(body)
        assert "error" in parsed

    def test_expected_value_never_in_response(self):
        policy = BearerToken("super-secret-token")
        result = policy.check(
            _headers(Authorization="Bearer wrong"),
            _query(),
            b"body",
            "path",
        )
        assert result is not None
        _, body = result
        assert "super-secret-token" not in body


# ---------------------------------------------------------------------------
# QueryToken unit tests
# ---------------------------------------------------------------------------


class TestQueryToken:
    def test_valid_query_token_passes(self):
        policy = QueryToken("token", "my-secret")
        result = policy.check(_headers(), _query(token="my-secret"), b"body", "path")
        assert result is None

    def test_wrong_query_token_returns_401(self):
        policy = QueryToken("token", "my-secret")
        result = policy.check(_headers(), _query(token="wrong"), b"body", "path")
        assert result is not None
        status, body = result
        assert status == 401
        assert "my-secret" not in body

    def test_missing_query_param_returns_401(self):
        policy = QueryToken("token", "my-secret")
        result = policy.check(_headers(), _query(), b"body", "path")
        assert result is not None
        status, _ = result
        assert status == 401

    def test_different_param_name(self):
        policy = QueryToken("api_key", "abc123")
        result = policy.check(_headers(), _query(api_key="abc123"), b"body", "path")
        assert result is None

    def test_empty_expected_token_returns_403(self):
        policy = QueryToken("token", "")
        result = policy.check(_headers(), _query(token=""), b"body", "path")
        assert result is not None
        status, _ = result
        assert status == 403

    def test_secret_ref_resolved_lazily(self):
        ref = MagicMock(spec=SecretRef)
        ref.value = "vault-secret"
        policy = QueryToken("t", ref)
        assert policy.check(_headers(), _query(t="vault-secret"), b"", "p") is None

    def test_secret_ref_rotation(self):
        ref = MagicMock(spec=SecretRef)
        policy = QueryToken("t", ref)
        ref.value = "v1"
        assert policy.check(_headers(), _query(t="v1"), b"", "p") is None
        assert policy.check(_headers(), _query(t="v2"), b"", "p") is not None
        ref.value = "v2"
        assert policy.check(_headers(), _query(t="v2"), b"", "p") is None
        assert policy.check(_headers(), _query(t="v1"), b"", "p") is not None

    def test_vault_error_returns_403(self):
        ref = MagicMock(spec=SecretRef)
        type(ref).value = property(lambda _: (_ for _ in ()).throw(RuntimeError("no vault")))
        policy = QueryToken("tok", ref)
        result = policy.check(_headers(), _query(tok="anything"), b"", "p")
        assert result is not None
        status, _ = result
        assert status == 403

    def test_expected_value_never_in_response(self):
        policy = QueryToken("token", "ultra-secret-value")
        result = policy.check(_headers(), _query(token="wrong"), b"body", "path")
        assert result is not None
        _, body = result
        assert "ultra-secret-value" not in body


# ---------------------------------------------------------------------------
# HmacSha256 unit tests
# ---------------------------------------------------------------------------


class TestHmacSha256:
    _SECRET = "webhook-secret"
    _BODY = b'{"action":"push","ref":"refs/heads/main"}'

    def test_valid_signature_passes(self):
        policy = HmacSha256(secret=self._SECRET)
        sig = _sign(self._SECRET, self._BODY)
        result = policy.check(
            _headers(**{"X-Hub-Signature-256": sig}),
            _query(),
            self._BODY,
            "github",
        )
        assert result is None

    def test_wrong_signature_returns_401(self):
        policy = HmacSha256(secret=self._SECRET)
        result = policy.check(
            _headers(**{"X-Hub-Signature-256": "sha256=badbad"}),
            _query(),
            self._BODY,
            "github",
        )
        assert result is not None
        status, body = result
        assert status == 401
        assert self._SECRET not in body

    def test_tampered_body_returns_401(self):
        policy = HmacSha256(secret=self._SECRET)
        sig = _sign(self._SECRET, self._BODY)
        tampered = b'{"action":"delete","ref":"refs/heads/main"}'
        result = policy.check(
            _headers(**{"X-Hub-Signature-256": sig}),
            _query(),
            tampered,
            "github",
        )
        assert result is not None
        status, _ = result
        assert status == 401

    def test_missing_header_returns_401(self):
        policy = HmacSha256(secret=self._SECRET)
        result = policy.check(_headers(), _query(), self._BODY, "github")
        assert result is not None
        status, _ = result
        assert status == 401

    def test_missing_prefix_in_header_returns_401(self):
        policy = HmacSha256(secret=self._SECRET)
        raw_hex = hmac.new(self._SECRET.encode(), self._BODY, hashlib.sha256).hexdigest()
        # Header has hex but no "sha256=" prefix
        result = policy.check(
            _headers(**{"X-Hub-Signature-256": raw_hex}),
            _query(),
            self._BODY,
            "github",
        )
        assert result is not None
        status, _ = result
        assert status == 401

    def test_custom_header_name(self):
        policy = HmacSha256(secret=self._SECRET, header="X-Signature")
        sig = _sign(self._SECRET, self._BODY)
        result = policy.check(
            _headers(**{"X-Signature": sig}),
            _query(),
            self._BODY,
            "path",
        )
        assert result is None

    def test_custom_prefix(self):
        policy = HmacSha256(secret=self._SECRET, prefix="v0=")
        sig = _sign(self._SECRET, self._BODY, prefix="v0=")
        result = policy.check(
            _headers(**{"X-Hub-Signature-256": sig}),
            _query(),
            self._BODY,
            "path",
        )
        assert result is None

    def test_empty_prefix_accepts_bare_hex(self):
        policy = HmacSha256(secret=self._SECRET, prefix="")
        raw_hex = hmac.new(self._SECRET.encode(), self._BODY, hashlib.sha256).hexdigest()
        result = policy.check(
            _headers(**{"X-Hub-Signature-256": raw_hex}),
            _query(),
            self._BODY,
            "path",
        )
        assert result is None

    def test_empty_body_signed_correctly(self):
        policy = HmacSha256(secret=self._SECRET)
        sig = _sign(self._SECRET, b"")
        result = policy.check(
            _headers(**{"X-Hub-Signature-256": sig}),
            _query(),
            b"",
            "path",
        )
        assert result is None

    def test_empty_secret_returns_403(self):
        policy = HmacSha256(secret="")
        result = policy.check(
            _headers(**{"X-Hub-Signature-256": _sign("", self._BODY)}),
            _query(),
            self._BODY,
            "path",
        )
        assert result is not None
        status, _ = result
        assert status == 403

    def test_secret_ref_resolved_lazily(self):
        ref = MagicMock(spec=SecretRef)
        ref.value = self._SECRET
        policy = HmacSha256(secret=ref)
        sig = _sign(self._SECRET, self._BODY)
        assert policy.check(_headers(**{"X-Hub-Signature-256": sig}), _query(), self._BODY, "p") is None

    def test_secret_ref_rotation(self):
        ref = MagicMock(spec=SecretRef)
        policy = HmacSha256(secret=ref)

        ref.value = "secret-v1"
        sig_v1 = _sign("secret-v1", self._BODY)
        assert policy.check(_headers(**{"X-Hub-Signature-256": sig_v1}), _query(), self._BODY, "p") is None

        # After rotation: new secret works, old signature fails
        ref.value = "secret-v2"
        sig_v2 = _sign("secret-v2", self._BODY)
        assert policy.check(_headers(**{"X-Hub-Signature-256": sig_v2}), _query(), self._BODY, "p") is None
        assert policy.check(_headers(**{"X-Hub-Signature-256": sig_v1}), _query(), self._BODY, "p") is not None

    def test_vault_error_returns_403(self):
        ref = MagicMock(spec=SecretRef)
        type(ref).value = property(lambda _: (_ for _ in ()).throw(RuntimeError("vault down")))
        policy = HmacSha256(secret=ref)
        result = policy.check(
            _headers(**{"X-Hub-Signature-256": "sha256=abc"}),
            _query(),
            self._BODY,
            "path",
        )
        assert result is not None
        status, _ = result
        assert status == 403

    def test_signature_not_leaked_in_response(self):
        policy = HmacSha256(secret=self._SECRET)
        result = policy.check(
            _headers(**{"X-Hub-Signature-256": "sha256=badhex"}),
            _query(),
            self._BODY,
            "github",
        )
        assert result is not None
        _, body = result
        assert self._SECRET not in body
        assert "badhex" not in body


# ---------------------------------------------------------------------------
# CallbackRegister integration tests
# ---------------------------------------------------------------------------


class TestCallbackRegisterWithAuth:
    """Test that invoke_webhook runs the auth policy before deserialization."""

    async def test_bearer_auth_passes_and_invokes_callback(self):
        register = _make_callback_register()
        wrapper = build_app_wrapper(status=AppStatus.RUNNING)

        called_with: list = []

        async def cb(body: WebhookBody) -> None:
            called_with.append(body)

        register.add_webhook_callback(
            wrapper,
            cb,
            "notify",
            WebhookBody,
            returns_response=False,
            auth_policy=BearerToken("good-token"),
        )

        with patch("domovoy.core.services.callback_register.get_main_config") as m:
            m.return_value.get_timezone.return_value = __import__("datetime").timezone.utc

            status, _ = await register.invoke_webhook(
                "test_app",
                "notify",
                b"{}",
                _headers(Authorization="Bearer good-token"),
                _query(),
            )

        assert status == 204

    async def test_bearer_auth_fails_before_deserialization(self):
        register = _make_callback_register()
        wrapper = build_app_wrapper(status=AppStatus.RUNNING)
        callback_invoked = False

        async def cb() -> None:
            nonlocal callback_invoked
            callback_invoked = True

        register.add_webhook_callback(
            wrapper,
            cb,
            "secure",
            WebhookBody,
            returns_response=False,
            auth_policy=BearerToken("good-token"),
        )

        with patch("domovoy.core.services.callback_register.get_main_config") as m:
            m.return_value.get_timezone.return_value = __import__("datetime").timezone.utc

            invoke_result = await register.invoke_webhook(
                "test_app",
                "secure",
                b"not-json-at-all",
                _headers(Authorization="Bearer wrong-token"),
                _query(),
            )

        status, body = invoke_result
        assert status == 401
        assert callback_invoked is False
        # Body is a JSON error but must not leak the expected token
        assert isinstance(body, str)
        assert "good-token" not in body

    async def test_missing_token_returns_401(self):
        register = _make_callback_register()
        wrapper = build_app_wrapper(status=AppStatus.RUNNING)

        async def cb() -> None:
            pass

        register.add_webhook_callback(
            wrapper,
            cb,
            "secure",
            WebhookBody,
            returns_response=False,
            auth_policy=BearerToken("secret"),
        )

        with patch("domovoy.core.services.callback_register.get_main_config") as m:
            m.return_value.get_timezone.return_value = __import__("datetime").timezone.utc

            status, _ = await register.invoke_webhook(
                "test_app",
                "secure",
                b"{}",
                _headers(),
                _query(),
            )

        assert status == 401

    async def test_query_token_auth(self):
        register = _make_callback_register()
        wrapper = build_app_wrapper(status=AppStatus.RUNNING)

        async def cb() -> None:
            pass

        register.add_webhook_callback(
            wrapper,
            cb,
            "cam",
            WebhookBody,
            returns_response=False,
            auth_policy=QueryToken("token", "cam-secret"),
        )

        with patch("domovoy.core.services.callback_register.get_main_config") as m:
            m.return_value.get_timezone.return_value = __import__("datetime").timezone.utc

            good = await register.invoke_webhook("test_app", "cam", b"{}", _headers(), _query(token="cam-secret"))
            bad = await register.invoke_webhook("test_app", "cam", b"{}", _headers(), _query(token="wrong"))

        assert good[0] == 204
        assert bad[0] == 401

    async def test_hmac_auth_valid_signature(self):
        secret = "hook-secret"
        body = b'{"event":"push"}'
        sig = _sign(secret, body)

        register = _make_callback_register()
        wrapper = build_app_wrapper(status=AppStatus.RUNNING)

        async def cb() -> None:
            pass

        register.add_webhook_callback(
            wrapper,
            cb,
            "github",
            WebhookBody,
            returns_response=False,
            auth_policy=HmacSha256(secret=secret),
        )

        with patch("domovoy.core.services.callback_register.get_main_config") as m:
            m.return_value.get_timezone.return_value = __import__("datetime").timezone.utc

            status, _ = await register.invoke_webhook(
                "test_app",
                "github",
                body,
                _headers(**{"X-Hub-Signature-256": sig}),
                _query(),
            )

        assert status == 204

    async def test_hmac_auth_tampered_body(self):
        secret = "hook-secret"
        original_body = b'{"event":"push"}'
        tampered_body = b'{"event":"delete"}'
        sig = _sign(secret, original_body)

        register = _make_callback_register()
        wrapper = build_app_wrapper(status=AppStatus.RUNNING)

        async def cb() -> None:
            pass

        register.add_webhook_callback(
            wrapper,
            cb,
            "github",
            WebhookBody,
            returns_response=False,
            auth_policy=HmacSha256(secret=secret),
        )

        with patch("domovoy.core.services.callback_register.get_main_config") as m:
            m.return_value.get_timezone.return_value = __import__("datetime").timezone.utc

            status, _ = await register.invoke_webhook(
                "test_app",
                "github",
                tampered_body,  # different body — signature mismatch
                _headers(**{"X-Hub-Signature-256": sig}),
                _query(),
            )

        assert status == 401

    async def test_no_auth_policy_invokes_callback(self):
        """Without an auth_policy, no per-webhook check runs."""
        register = _make_callback_register()
        wrapper = build_app_wrapper(status=AppStatus.RUNNING)
        callback_ran = False

        async def cb(body: WebhookBody, data: object) -> None:
            nonlocal callback_ran
            callback_ran = True

        register.add_webhook_callback(
            wrapper,
            cb,
            "open",
            WebhookBody,
            returns_response=False,
            auth_policy=None,
        )

        with patch("domovoy.core.services.callback_register.get_main_config") as m:
            m.return_value.get_timezone.return_value = __import__("datetime").timezone.utc

            status, _ = await register.invoke_webhook("test_app", "open", b"{}", _headers(), _query())

        # Fire-and-forget: status is 204 immediately; callback runs in background
        assert status == 204

    async def test_auth_policy_stored_in_registration(self):
        register = _make_callback_register()
        wrapper = build_app_wrapper(status=AppStatus.RUNNING)
        policy = BearerToken("tok")

        async def cb() -> None:
            pass

        cid = register.add_webhook_callback(
            wrapper,
            cb,
            "path",
            WebhookBody,
            returns_response=False,
            auth_policy=policy,
        )

        assert wrapper.webhook_callbacks[cid].auth_policy is policy


# ---------------------------------------------------------------------------
# webhook_has_own_auth tests
# ---------------------------------------------------------------------------


class TestWebhookHasOwnAuth:
    def test_returns_true_for_path_with_policy(self):
        register = _make_callback_register()
        wrapper = build_app_wrapper(status=AppStatus.RUNNING)

        async def cb() -> None:
            pass

        register.add_webhook_callback(
            wrapper,
            cb,
            "secure",
            WebhookBody,
            returns_response=False,
            auth_policy=BearerToken("tok"),
        )

        assert register.webhook_has_own_auth("test_app", "secure") is True

    def test_returns_false_for_path_without_policy(self):
        register = _make_callback_register()
        wrapper = build_app_wrapper(status=AppStatus.RUNNING)

        async def cb() -> None:
            pass

        register.add_webhook_callback(
            wrapper,
            cb,
            "open",
            WebhookBody,
            returns_response=False,
            auth_policy=None,
        )

        assert register.webhook_has_own_auth("test_app", "open") is False

    def test_returns_false_for_unknown_path(self):
        register = _make_callback_register()
        assert register.webhook_has_own_auth("no_app", "no_path") is False


# ---------------------------------------------------------------------------
# E2E: global gate bypass when per-webhook auth is present
# ---------------------------------------------------------------------------


class TestGlobalGateBypass:
    """Per-webhook auth replaces the global bearer gate for that path."""

    async def test_global_gate_skipped_when_per_webhook_auth_set(self):
        """When webhook_has_own_auth returns True, the global gate must not reject the request."""
        # invoke_webhook returns 204 (simulates auth check passed at invoke level)
        invoke = AsyncMock(return_value=(204, ""))
        # Tell the middleware that this path has its own auth
        has_own_auth = MagicMock(return_value=True)

        app = _build_webapi(
            invoke_webhook=invoke,
            webhook_has_own_auth=has_own_auth,
            config=WebApiConfig(
                graphql=GraphQLConfig(enabled=False),
                auth_token="global-secret",
                webhooks=WebhooksConfig(auth_required=True),
            ),
        )

        async with TestClient(TestServer(app)) as client:
            # No global bearer token — middleware must skip for this path
            resp = await client.post(
                "/apps/my_app/secure",
                json={},
                # Intentionally omit Authorization header
            )

        assert resp.status == 204

    async def test_global_gate_enforced_when_no_per_webhook_auth(self):
        """When webhook_has_own_auth returns False, the global gate must still reject."""
        invoke = AsyncMock(return_value=(204, ""))
        has_own_auth = MagicMock(return_value=False)

        app = _build_webapi(
            invoke_webhook=invoke,
            webhook_has_own_auth=has_own_auth,
            config=WebApiConfig(
                graphql=GraphQLConfig(enabled=False),
                auth_token="global-secret",
                webhooks=WebhooksConfig(auth_required=True),
            ),
        )

        async with TestClient(TestServer(app)) as client:
            # No global bearer token — global gate should reject
            no_token = await client.post("/apps/my_app/open", json={})
            # With global bearer token — global gate should pass
            with_token = await client.post(
                "/apps/my_app/open",
                json={},
                headers={"Authorization": "Bearer global-secret"},
            )

        assert no_token.status == 401
        assert with_token.status == 204

    async def test_global_gate_enforced_when_bypass_checker_is_none(self):
        """When webhook_has_own_auth is not provided, global gate always applies."""
        invoke = AsyncMock(return_value=(204, ""))

        app = _build_webapi(
            invoke_webhook=invoke,
            webhook_has_own_auth=None,  # no bypass checker
            config=WebApiConfig(
                graphql=GraphQLConfig(enabled=False),
                auth_token="global-secret",
                webhooks=WebhooksConfig(auth_required=True),
            ),
        )

        async with TestClient(TestServer(app)) as client:
            no_token = await client.post("/apps/my_app/path", json={})
            with_token = await client.post(
                "/apps/my_app/path",
                json={},
                headers={"Authorization": "Bearer global-secret"},
            )

        assert no_token.status == 401
        assert with_token.status == 204

    async def test_per_webhook_auth_401_returned_even_when_global_gate_bypassed(self):
        """After global gate bypass, invoke_webhook can still return 401 from per-webhook auth."""
        invoke = AsyncMock(return_value=(401, json.dumps({"error": "Unauthorized"})))
        has_own_auth = MagicMock(return_value=True)

        app = _build_webapi(
            invoke_webhook=invoke,
            webhook_has_own_auth=has_own_auth,
            config=WebApiConfig(
                graphql=GraphQLConfig(enabled=False),
                auth_token="global-secret",
                webhooks=WebhooksConfig(auth_required=True),
            ),
        )

        async with TestClient(TestServer(app)) as client:
            resp = await client.post("/apps/my_app/secure", json={})
            text = await resp.text()

        assert resp.status == 401
        data = json.loads(text)
        assert "error" in data


# ---------------------------------------------------------------------------
# Error response format tests
# ---------------------------------------------------------------------------


class TestAuthErrorResponses:
    """Auth errors must return valid JSON with no secret leakage."""

    def test_bearer_error_json(self):
        result = BearerToken("tok").check(_headers(), _query(), b"", "p")
        assert result is not None
        status, body = result
        assert status == 401
        parsed = json.loads(body)
        assert isinstance(parsed, dict)
        assert "error" in parsed

    def test_query_error_json(self):
        result = QueryToken("t", "tok").check(_headers(), _query(), b"", "p")
        assert result is not None
        status, body = result
        assert status == 401
        parsed = json.loads(body)
        assert "error" in parsed

    def test_hmac_error_json(self):
        result = HmacSha256(secret="s").check(_headers(), _query(), b"", "p")
        assert result is not None
        status, body = result
        assert status == 401
        parsed = json.loads(body)
        assert "error" in parsed

    def test_config_error_json(self):
        result = BearerToken("").check(_headers(Authorization="Bearer x"), _query(), b"", "p")
        assert result is not None
        status, body = result
        assert status == 403
        parsed = json.loads(body)
        assert "error" in parsed

    def test_error_constants_are_valid_json(self):
        json.loads(_ERR_UNAUTHORIZED)
        json.loads(_ERR_CONFIG)


# ---------------------------------------------------------------------------
# Constant-time: ensure comparisons don't early-exit on first different byte
# ---------------------------------------------------------------------------


class TestConstantTimeComparison:
    """Regression guard: HmacSha256 must use hmac.compare_digest not ==."""

    def test_compare_digest_used_for_bearer(self):
        # This tests the behaviour, not the internals: both wrong-prefix and
        # wrong-value-same-length must fail.
        policy = BearerToken("abcdef")
        assert policy.check(_headers(Authorization="Bearer abcdef"), _query(), b"", "p") is None
        assert policy.check(_headers(Authorization="Bearer abcdeg"), _query(), b"", "p") is not None
        assert policy.check(_headers(Authorization="Bearer ABCDEF"), _query(), b"", "p") is not None

    def test_bearer_comparison_actually_uses_compare_digest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The bearer path must be constant-time, not an early-exit ``==``.

        ``test_compare_digest_used_for_bearer`` above only proves wrong tokens
        are rejected.  This one pins the mechanism: an app webhook guarded only by
        this bearer check is common, so
        swapping in a plain comparison would open a real timing oracle while
        every behavioural test kept passing.
        """
        calls: list[tuple[bytes, bytes]] = []
        real = hmac.compare_digest

        def _spy(a: bytes, b: bytes) -> bool:
            calls.append((a, b))
            return real(a, b)

        monkeypatch.setattr(hmac, "compare_digest", _spy)

        policy = BearerToken("abcdef")
        assert policy.check(_headers(Authorization="Bearer abcdef"), _query(), b"", "p") is None
        assert calls == [(b"abcdef", b"abcdef")]

    def test_hmac_fails_on_one_bit_flip(self):
        secret = "s"
        body = b"payload"
        good_sig = _sign(secret, body)
        # Flip the last hex character
        flipped = good_sig[:-1] + ("0" if good_sig[-1] != "0" else "1")

        policy = HmacSha256(secret=secret)
        assert policy.check(_headers(**{"X-Hub-Signature-256": good_sig}), _query(), body, "p") is None
        assert policy.check(_headers(**{"X-Hub-Signature-256": flipped}), _query(), body, "p") is not None
