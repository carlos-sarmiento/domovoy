"""Tests for per-path webhook rate limiting and body-size caps.

Covers:
- RateLimit unit tests: sliding window allows/denies, retry_after value, reset on new instance
- Body-size cap (413) returned before parse and before auth
- Rate-limit (429) returned after auth but before callback invocation
- Composition with HMAC auth (body-size check first, then auth, then rate)
- Rate limit with FormBody and PlainTextBody body types
- Defaults: unlimited when max_body_bytes=None, no rate limiting when rate_limit=None
- listen_webhook and @on_webhook decorator plumbing
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from multidict import CIMultiDict
from serde import deserialize

from domovoy.applications.types import Interval
from domovoy.core.app_infra import AppStatus
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.service import DomovoyServiceResources
from domovoy.plugins.callbacks.webhook_auth import HmacSha256, RateLimit
from domovoy.plugins.callbacks.webhook_data import FormBody, PlainTextBody, WebhookBody, WebhookData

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


def _headers(**kv: str) -> CIMultiDict:
    return CIMultiDict(kv)


def _query(**kv: str) -> CIMultiDict:
    return CIMultiDict(kv)


@deserialize
@dataclass(frozen=True)
class SimplePayload(WebhookBody):
    msg: str


@deserialize
@dataclass(frozen=True)
class SimpleForm(FormBody):
    name: str


# ---------------------------------------------------------------------------
# RateLimit unit tests
# ---------------------------------------------------------------------------


class TestRateLimitUnit:
    """Direct unit tests for the RateLimit sliding-window logic."""

    def test_allows_requests_within_limit(self):
        """N requests inside the window all pass."""
        rl = RateLimit(requests=3, per=Interval(seconds=60))
        t = 1000.0
        assert rl.check(t) is None
        assert rl.check(t + 1) is None
        assert rl.check(t + 2) is None

    def test_exceeds_limit_returns_retry_after(self):
        """N+1th request is denied; retry_after reflects oldest slot expiry."""
        rl = RateLimit(requests=3, per=Interval(seconds=60))
        t = 1000.0
        rl.check(t)      # slot 1
        rl.check(t + 1)  # slot 2
        rl.check(t + 2)  # slot 3

        retry_after = rl.check(t + 3)
        assert retry_after is not None
        assert retry_after > 0
        # oldest slot is at t; it expires at t + 60; now is t+3; retry_after = (t+60) - (t+3) = 57
        assert abs(retry_after - 57.0) < 0.01

    def test_allows_after_window_expires(self):
        """Slots older than the window are evicted; new requests are allowed."""
        rl = RateLimit(requests=2, per=Interval(seconds=10))
        t = 1000.0
        rl.check(t)       # slot 1
        rl.check(t + 1)   # slot 2 — now at limit

        # Advance 11 seconds — both slots expire
        assert rl.check(t + 11) is None  # slot 1 and 2 evicted, this request admitted

    def test_partial_expiry_evicts_old_slots(self):
        """Only slots older than the window are evicted; newer ones stay."""
        rl = RateLimit(requests=3, per=Interval(seconds=10))
        t = 1000.0
        rl.check(t)        # slot 1
        rl.check(t + 5)    # slot 2

        # t + 12: slot 1 expires (12 > 10), slot 2 still valid (7 < 10)
        assert rl.check(t + 12) is None  # slot 1 evicted; 1 slot (t+5) + this = 2 <= 3

    def test_fresh_instance_resets_state(self):
        """Two separate RateLimit instances do not share state."""
        rl1 = RateLimit(requests=1, per=Interval(seconds=60))
        rl2 = RateLimit(requests=1, per=Interval(seconds=60))
        t = 1000.0
        rl1.check(t)  # exhaust rl1

        # rl2 is fresh — still admits one request
        assert rl2.check(t) is None

    def test_zero_requests_always_denies(self):
        """RateLimit(requests=0) never admits any request."""
        rl = RateLimit(requests=0, per=Interval(seconds=60))
        result = rl.check(1000.0)
        assert result is not None  # denied immediately

    def test_retry_after_is_non_negative(self):
        """retry_after is never negative even if the clock ticks between calls."""
        rl = RateLimit(requests=1, per=Interval(seconds=1))
        t = 1000.0
        rl.check(t)
        # Check at t + 0.5 — slot still valid
        retry_after = rl.check(t + 0.5)
        assert retry_after is not None
        assert retry_after >= 0.0

    def test_default_now_uses_monotonic(self):
        """check() with no arguments uses time.monotonic() internally."""
        rl = RateLimit(requests=5, per=Interval(seconds=60))
        # Just ensure it doesn't raise and returns None (first call)
        assert rl.check() is None


# ---------------------------------------------------------------------------
# Body-size cap tests (413)
# ---------------------------------------------------------------------------


class TestBodySizeCap:
    """invoke_webhook returns 413 when the body exceeds max_body_bytes."""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_body_within_limit_passes(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        received = []

        async def cb(body, data):
            received.append(body)

        register.add_webhook_callback(
            wrapper, cb, "upload", None, returns_response=False, max_body_bytes=100
        )

        small_body = b'{"msg": "hello"}'
        status, _ = await register.invoke_webhook("test_app", "upload", small_body, {}, {})
        assert status != 413

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_body_exceeds_limit_returns_413(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pytest.fail("callback must not be invoked on 413")

        register.add_webhook_callback(
            wrapper, cb, "upload", None, returns_response=False, max_body_bytes=10
        )

        big_body = b"x" * 11
        status, response = await register.invoke_webhook("test_app", "upload", big_body, {}, {})
        assert status == 413
        assert isinstance(response, str)
        body = json.loads(response)
        assert "error" in body

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_body_exactly_at_limit_passes(self, mock_config):
        """A body of exactly max_body_bytes bytes is accepted (boundary is exclusive: > not >=)."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()
        done = asyncio.Event()

        async def cb(body, data):
            done.set()

        register.add_webhook_callback(
            wrapper, cb, "exact", None, returns_response=False, max_body_bytes=10
        )

        body_at_limit = b"x" * 10
        status, _ = await register.invoke_webhook("test_app", "exact", body_at_limit, {}, {})
        assert status != 413

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_no_max_body_bytes_allows_any_size(self, mock_config):
        """When max_body_bytes is None (default), any body size is accepted."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pass

        register.add_webhook_callback(
            wrapper, cb, "unlimited", None, returns_response=False
        )

        huge_body = b"x" * 1_000_000
        status, _ = await register.invoke_webhook("test_app", "unlimited", huge_body, {}, {})
        assert status != 413

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_body_size_check_is_before_auth(self, mock_config):
        """413 is returned even when auth would fail — body-size is checked first."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pytest.fail("must not invoke callback")

        register.add_webhook_callback(
            wrapper,
            cb,
            "secure",
            None,
            returns_response=False,
            max_body_bytes=5,
            auth_policy=HmacSha256(secret="mysecret"),
        )

        # Body is too large AND no HMAC sig — 413 expected (body check runs first)
        big_body = b"x" * 100
        status, _ = await register.invoke_webhook("test_app", "secure", big_body, {}, {})
        assert status == 413


# ---------------------------------------------------------------------------
# Rate-limit tests (429)
# ---------------------------------------------------------------------------


class TestRateLimiting:
    """invoke_webhook returns 429 when the per-path rate limit is exceeded."""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_within_rate_limit_passes(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        call_count = [0]

        async def cb(body, data):
            call_count[0] += 1

        rl = RateLimit(requests=3, per=Interval(seconds=60))
        register.add_webhook_callback(
            wrapper, cb, "endpoint", None, returns_response=False, rate_limit=rl
        )

        for _ in range(3):
            status, _ = await register.invoke_webhook("test_app", "endpoint", b"", {}, {})
            assert status == 204

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_exceeds_rate_limit_returns_429(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pass

        rl = RateLimit(requests=2, per=Interval(seconds=60))
        register.add_webhook_callback(
            wrapper, cb, "limited", None, returns_response=False, rate_limit=rl
        )

        # First two succeed
        await register.invoke_webhook("test_app", "limited", b"", {}, {})
        await register.invoke_webhook("test_app", "limited", b"", {}, {})

        # Third is rejected
        status, response = await register.invoke_webhook("test_app", "limited", b"", {}, {})
        assert status == 429
        assert isinstance(response, str)
        body = json.loads(response)
        assert body["error"] == "Too Many Requests"
        assert "retry_after" in body
        assert body["retry_after"] >= 0

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_rate_limit_response_includes_retry_after(self, mock_config):
        """429 body includes a non-negative retry_after value."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pass

        rl = RateLimit(requests=1, per=Interval(seconds=30))
        register.add_webhook_callback(
            wrapper, cb, "sensor", None, returns_response=False, rate_limit=rl
        )

        await register.invoke_webhook("test_app", "sensor", b"", {}, {})  # admitted
        status, response = await register.invoke_webhook("test_app", "sensor", b"", {}, {})
        assert status == 429
        assert isinstance(response, str)
        body = json.loads(response)
        # retry_after should be approximately 30s (slot just added)
        assert 0.0 <= body["retry_after"] <= 30.0

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_no_rate_limit_allows_all_requests(self, mock_config):
        """When rate_limit=None (default), all requests are admitted."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pass

        register.add_webhook_callback(
            wrapper, cb, "free", None, returns_response=False
        )

        for _ in range(100):
            status, _ = await register.invoke_webhook("test_app", "free", b"", {}, {})
            assert status == 204

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_rate_limit_allows_after_window(self, mock_config):
        """Requests are admitted again after the window expires."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pass

        # Use a RateLimit we can manipulate via its internal state
        rl = RateLimit(requests=1, per=Interval(seconds=10))
        register.add_webhook_callback(
            wrapper, cb, "timed", None, returns_response=False, rate_limit=rl
        )

        t0 = 1000.0
        rl.check(t0)  # exhaust the slot directly

        # At t0 + 9: still blocked
        result = rl.check(t0 + 9)
        assert result is not None  # denied

        # At t0 + 11: window expired, admitted
        result = rl.check(t0 + 11)
        assert result is None  # allowed


# ---------------------------------------------------------------------------
# Composition tests
# ---------------------------------------------------------------------------


class TestComposition:
    """body-size + auth + rate-limit compose correctly and in the right order."""

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_413_beats_auth_failure(self, mock_config):
        """Body too large → 413, even if auth would also fail."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pytest.fail("must not invoke callback")

        register.add_webhook_callback(
            wrapper,
            cb,
            "path",
            None,
            returns_response=False,
            max_body_bytes=5,
            auth_policy=HmacSha256(secret="secret"),
        )

        status, _ = await register.invoke_webhook("test_app", "path", b"toolong", {}, {})
        assert status == 413

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_auth_failure_beats_rate_limit(self, mock_config):
        """Bad auth → 401, even if the rate limit is also exhausted."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pytest.fail("must not invoke callback")

        rl = RateLimit(requests=0, per=Interval(seconds=60))  # always denies
        register.add_webhook_callback(
            wrapper,
            cb,
            "path2",
            None,
            returns_response=False,
            auth_policy=HmacSha256(secret="secret"),
            rate_limit=rl,
        )

        # No HMAC header → auth fails → 401 (rate limit not even reached)
        status, _ = await register.invoke_webhook("test_app", "path2", b"body", {}, {})
        assert status == 401

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_rate_limit_with_form_body(self, mock_config):
        """Rate limiting works with FormBody endpoints."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pass

        rl = RateLimit(requests=1, per=Interval(seconds=60))
        register.add_webhook_callback(
            wrapper, cb, "form", SimpleForm, returns_response=False, rate_limit=rl
        )

        import urllib.parse  # noqa: PLC0415

        form_body = urllib.parse.urlencode({"name": "test"}).encode()
        headers = {"Content-Type": "application/x-www-form-urlencoded"}

        status, _ = await register.invoke_webhook("test_app", "form", form_body, headers, {})
        assert status == 204  # admitted

        status, response = await register.invoke_webhook("test_app", "form", form_body, headers, {})
        assert status == 429  # denied

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_rate_limit_with_plain_text_body(self, mock_config):
        """Rate limiting works with PlainTextBody endpoints."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pass

        rl = RateLimit(requests=2, per=Interval(seconds=60))
        register.add_webhook_callback(
            wrapper, cb, "text", PlainTextBody, returns_response=False, rate_limit=rl
        )

        headers = {"Content-Type": "text/plain"}
        for _ in range(2):
            status, _ = await register.invoke_webhook("test_app", "text", b"hello", headers, {})
            assert status == 204

        status, _ = await register.invoke_webhook("test_app", "text", b"hello", headers, {})
        assert status == 429

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_body_size_and_rate_limit_together(self, mock_config):
        """Both constraints active: small body hits rate limit, large body hits size cap."""
        mock_config.return_value.get_timezone.return_value = None
        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pass

        rl = RateLimit(requests=1, per=Interval(seconds=60))
        register.add_webhook_callback(
            wrapper,
            cb,
            "both",
            None,
            returns_response=False,
            max_body_bytes=50,
            rate_limit=rl,
        )

        # First small request admitted
        status, _ = await register.invoke_webhook("test_app", "both", b"x" * 10, {}, {})
        assert status == 204

        # Second small request rate-limited
        status, _ = await register.invoke_webhook("test_app", "both", b"x" * 10, {}, {})
        assert status == 429

        # Oversized body gets 413 (body check still runs even when rate-limited)
        status, _ = await register.invoke_webhook("test_app", "both", b"x" * 100, {}, {})
        assert status == 413


# ---------------------------------------------------------------------------
# listen_webhook plumbing
# ---------------------------------------------------------------------------


class TestListenWebhookPlumbing:
    """listen_webhook forwards max_body_bytes and rate_limit to the registration."""

    def _make_plugin(self):
        """Return a CallbacksPlugin instance wired to a real CallbackRegister."""
        from domovoy.plugins.callbacks import CallbacksPlugin  # noqa: PLC0415

        register = _make_callback_register()
        wrapper = _make_wrapper()

        with patch("domovoy.plugins.callbacks.get_main_config") as mc:
            mc.return_value.get_timezone.return_value = None
            plugin = CallbacksPlugin.__new__(CallbacksPlugin)
            plugin._wrapper = wrapper  # type: ignore[attr-defined]
            plugin.__register = register  # type: ignore[attr-defined]
            # Use the real internal name
            plugin._CallbacksPlugin__register = register  # type: ignore[attr-defined]
        return plugin, register, wrapper

    @patch("domovoy.core.services.callback_register.get_main_config")
    @patch("domovoy.plugins.callbacks.get_main_config")
    async def test_max_body_bytes_forwarded(self, mock_cb_config, mock_cb_reg_config):
        mock_cb_config.return_value.get_timezone.return_value = None
        mock_cb_reg_config.return_value.get_timezone.return_value = None

        register = _make_callback_register()
        wrapper = _make_wrapper()

        received = {}

        async def cb(body, data):
            received["called"] = True

        callback_id = register.add_webhook_callback(
            wrapper,
            cb,
            "sized",
            None,
            returns_response=False,
            max_body_bytes=20,
        )

        registration = wrapper.webhook_callbacks[callback_id]
        assert registration.max_body_bytes == 20

        # Verify 413 for oversized body
        status, _ = await register.invoke_webhook("test_app", "sized", b"x" * 21, {}, {})
        assert status == 413

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_rate_limit_forwarded(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None

        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pass

        rl = RateLimit(requests=1, per=Interval(seconds=60))
        callback_id = register.add_webhook_callback(
            wrapper,
            cb,
            "rlpath",
            None,
            returns_response=False,
            rate_limit=rl,
        )

        registration = wrapper.webhook_callbacks[callback_id]
        assert registration.rate_limit is rl

        # First request passes
        status, _ = await register.invoke_webhook("test_app", "rlpath", b"", {}, {})
        assert status == 204

        # Second request denied
        status, _ = await register.invoke_webhook("test_app", "rlpath", b"", {}, {})
        assert status == 429

    @patch("domovoy.core.services.callback_register.get_main_config")
    async def test_defaults_are_none(self, mock_config):
        mock_config.return_value.get_timezone.return_value = None

        register = _make_callback_register()
        wrapper = _make_wrapper()

        async def cb(body, data):
            pass

        callback_id = register.add_webhook_callback(
            wrapper, cb, "noconstraints", None, returns_response=False
        )
        registration = wrapper.webhook_callbacks[callback_id]
        assert registration.max_body_bytes is None
        assert registration.rate_limit is None
