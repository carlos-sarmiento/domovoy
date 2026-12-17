from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from serde import deserialize, serialize

from domovoy.applications.types import Interval, Retry
from domovoy.core.services.http import (
    BasicAuth,
    BearerAuth,
    HeaderAuth,
    HttpCore,
    HttpRequestError,
)
from domovoy.core.services.secrets.secret_ref import SecretRef
from domovoy.plugins.http import HttpPlugin

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from domovoy.core.app_infra import AppWrapper


@deserialize
@serialize
@dataclass
class SamplePayload:
    name: str
    count: int


@dataclass
class _ServerState:
    """Mutable state shared with request handlers for assertions/behavior."""

    hits: int = 0
    seen_headers: dict[str, str] | None = None
    fail_times: int = 0  # respond 503 for this many initial requests
    delay_seconds: float = 0.0


@pytest.fixture
async def http_core() -> AsyncIterator[HttpCore]:
    core = HttpCore()
    try:
        yield core
    finally:
        await core.stop()


@pytest.fixture
def make_plugin(
    make_app_wrapper: Callable[..., AppWrapper],
) -> Callable[[HttpCore], HttpPlugin]:
    def _factory(core: HttpCore) -> HttpPlugin:
        wrapper = make_app_wrapper()
        plugin = HttpPlugin("http", wrapper, core)
        plugin.prepare()
        return plugin

    return _factory


@pytest.fixture
async def server() -> AsyncIterator[tuple[str, _ServerState]]:
    state = _ServerState(seen_headers={})

    async def json_handler(request: web.Request) -> web.Response:
        state.hits += 1
        assert state.seen_headers is not None
        state.seen_headers.update(request.headers)
        if state.delay_seconds:
            await asyncio.sleep(state.delay_seconds)
        if state.fail_times > 0 and state.hits <= state.fail_times:
            return web.Response(status=503, text="temporarily unavailable")
        return web.json_response({"name": "widget", "count": 3})

    async def echo_handler(request: web.Request) -> web.Response:
        state.hits += 1
        body = await request.json()
        return web.json_response({"received": body})

    async def not_found_handler(_request: web.Request) -> web.Response:
        state.hits += 1
        return web.Response(status=404, text='{"error": "nope"}')

    async def bad_json_handler(_request: web.Request) -> web.Response:
        return web.Response(status=200, text="this is not json", content_type="text/plain")

    async def text_handler(_request: web.Request) -> web.Response:
        return web.Response(status=200, text="hello world", content_type="text/plain")

    app = web.Application()
    app.router.add_get("/json", json_handler)
    app.router.add_post("/echo", echo_handler)
    app.router.add_get("/notfound", not_found_handler)
    app.router.add_get("/badjson", bad_json_handler)
    app.router.add_get("/text", text_handler)

    test_server = TestServer(app)
    await test_server.start_server()
    base_url = str(test_server.make_url("")).rstrip("/")
    try:
        yield base_url, state
    finally:
        await test_server.close()


class TestGetJson:
    async def test_get_json_untyped(self, http_core, make_plugin, server):
        base_url, _ = server
        plugin = make_plugin(http_core)

        result = await plugin.get_json(f"{base_url}/json")

        assert result == {"name": "widget", "count": 3}

    async def test_get_json_typed(self, http_core, make_plugin, server):
        base_url, _ = server
        plugin = make_plugin(http_core)

        result = await plugin.get_json(f"{base_url}/json", into=SamplePayload)

        assert isinstance(result, SamplePayload)
        assert result.name == "widget"
        assert result.count == 3


class TestPostJson:
    async def test_post_json_dataclass_body(self, http_core, make_plugin, server):
        base_url, _ = server
        plugin = make_plugin(http_core)

        result = await plugin.post_json(
            f"{base_url}/echo",
            body=SamplePayload(name="a", count=7),
        )

        assert result == {"received": {"name": "a", "count": 7}}

    async def test_post_json_dict_body(self, http_core, make_plugin, server):
        base_url, _ = server
        plugin = make_plugin(http_core)

        result = await plugin.post_json(f"{base_url}/echo", body={"x": 1})

        assert result == {"received": {"x": 1}}


class TestStatusErrors:
    async def test_404_raises_with_status_and_body(self, http_core, make_plugin, server):
        base_url, _ = server
        plugin = make_plugin(http_core)

        with pytest.raises(HttpRequestError) as exc_info:
            await plugin.get_json(f"{base_url}/notfound")

        err = exc_info.value
        assert err.status == 404
        assert err.body_snippet is not None
        assert "nope" in err.body_snippet
        assert "404" in str(err)

    async def test_4xx_is_not_retried(self, http_core, make_plugin, server):
        base_url, state = server
        plugin = make_plugin(http_core)

        with pytest.raises(HttpRequestError):
            await plugin.get_json(
                f"{base_url}/notfound",
                retries=Retry(attempts=3),
            )

        # 404 is deterministic, so only a single attempt should have been made.
        assert state.hits == 1


class TestTypedParseFailure:
    async def test_bad_json_body_raises(self, http_core, make_plugin, server):
        base_url, _ = server
        plugin = make_plugin(http_core)

        with pytest.raises(HttpRequestError) as exc_info:
            await plugin.get_json(f"{base_url}/badjson")

        assert "JSON" in str(exc_info.value)

    async def test_shape_mismatch_raises(self, http_core, make_plugin, server):
        base_url, _ = server
        plugin = make_plugin(http_core)

        @deserialize
        @dataclass
        class Mismatch:
            required_field: str

        with pytest.raises(HttpRequestError) as exc_info:
            await plugin.get_json(f"{base_url}/json", into=Mismatch)

        assert "Mismatch" in str(exc_info.value)


class TestTimeout:
    async def test_timeout_raises_http_request_error(self, http_core, make_plugin, server):
        base_url, state = server
        state.delay_seconds = 0.5
        plugin = make_plugin(http_core)

        with pytest.raises(HttpRequestError) as exc_info:
            await plugin.get_json(
                f"{base_url}/json",
                timeout=Interval(milliseconds=50),
            )

        assert exc_info.value.status is None
        assert "timed out" in str(exc_info.value)


class TestRetries:
    async def test_retries_recover_after_5xx(self, http_core, make_plugin, server):
        base_url, state = server
        state.fail_times = 2
        plugin = make_plugin(http_core)

        result = await plugin.get_json(
            f"{base_url}/json",
            into=SamplePayload,
            retries=Retry(attempts=3, backoff=Interval(milliseconds=1)),
        )

        assert result.name == "widget"
        assert state.hits == 3  # two 503s + one success

    async def test_retries_exhausted_raises(self, http_core, make_plugin, server):
        base_url, state = server
        state.fail_times = 5
        plugin = make_plugin(http_core)

        with pytest.raises(HttpRequestError) as exc_info:
            await plugin.get_json(
                f"{base_url}/json",
                retries=Retry(attempts=2, backoff=Interval(milliseconds=1)),
            )

        assert exc_info.value.status == 503
        assert state.hits == 2


class TestAuth:
    async def test_bearer_auth_sets_header(self, http_core, make_plugin, server):
        base_url, state = server
        plugin = make_plugin(http_core)

        await plugin.get_json(f"{base_url}/json", bearer="my-token")

        assert state.seen_headers is not None
        assert state.seen_headers["Authorization"] == "Bearer my-token"

    async def test_bearer_auth_from_secret_ref(self, http_core, make_plugin, server):
        base_url, state = server
        plugin = make_plugin(http_core)

        ref = SecretRef("api_key")
        ref._bind(lambda _key: "secret-value")

        await plugin.request("GET", f"{base_url}/json", auth=BearerAuth(ref))

        assert state.seen_headers is not None
        assert state.seen_headers["Authorization"] == "Bearer secret-value"

    async def test_secret_ref_resolved_per_request(self, http_core, make_plugin, server):
        """Vault rotation must be picked up without recreating the request."""
        base_url, state = server
        plugin = make_plugin(http_core)

        current = {"token": "first"}
        ref = SecretRef("api_key")
        ref._bind(lambda _key: current["token"])
        auth = BearerAuth(ref)

        await plugin.request("GET", f"{base_url}/json", auth=auth)
        assert state.seen_headers["Authorization"] == "Bearer first"

        current["token"] = "second"
        await plugin.request("GET", f"{base_url}/json", auth=auth)
        assert state.seen_headers["Authorization"] == "Bearer second"

    async def test_basic_auth_sets_header(self, http_core, make_plugin, server):
        base_url, state = server
        plugin = make_plugin(http_core)

        await plugin.request("GET", f"{base_url}/json", auth=BasicAuth("user", "pass"))

        assert state.seen_headers is not None
        expected = "Basic dXNlcjpwYXNz"  # base64 of "user:pass"
        assert state.seen_headers["Authorization"] == expected

    async def test_header_auth_sets_custom_header(self, http_core, make_plugin, server):
        base_url, state = server
        plugin = make_plugin(http_core)

        await plugin.request("GET", f"{base_url}/json", auth=HeaderAuth("X-API-Key", "abc123"))

        assert state.seen_headers is not None
        assert state.seen_headers["X-API-Key"] == "abc123"

    async def test_bearer_and_auth_together_rejected(self, http_core, make_plugin, server):
        base_url, _ = server
        plugin = make_plugin(http_core)

        with pytest.raises(ValueError, match="not both"):
            await plugin.request(
                "GET",
                f"{base_url}/json",
                bearer="a",
                auth=BearerAuth("b"),
            )


class TestDefaults:
    async def test_default_headers_and_auth_applied(self, http_core, make_plugin, server):
        base_url, state = server
        plugin = make_plugin(http_core)

        plugin.set_defaults(headers={"X-App": "domovoy"}, bearer="default-token")

        await plugin.get_json(f"{base_url}/json")

        assert state.seen_headers is not None
        assert state.seen_headers["X-App"] == "domovoy"
        assert state.seen_headers["Authorization"] == "Bearer default-token"

    async def test_per_request_auth_overrides_default(self, http_core, make_plugin, server):
        base_url, state = server
        plugin = make_plugin(http_core)
        plugin.set_defaults(bearer="default-token")

        await plugin.get_json(f"{base_url}/json", bearer="override-token")

        assert state.seen_headers["Authorization"] == "Bearer override-token"


class TestRawResponse:
    async def test_request_returns_raw_response(self, http_core, make_plugin, server):
        base_url, _ = server
        plugin = make_plugin(http_core)

        resp = await plugin.request("GET", f"{base_url}/text")

        assert resp.status == 200
        assert resp.text() == "hello world"
        assert resp.content == b"hello world"
        assert resp.is_success()


class TestSessionCleanup:
    async def test_session_created_lazily(self):
        core = HttpCore()
        # No request made yet: nothing to clean up, stop must be safe.
        await core.stop()

    async def test_session_closed_on_stop(self, make_plugin, server):
        base_url, _ = server
        core = HttpCore()
        plugin = make_plugin(core)

        await plugin.get_json(f"{base_url}/json")
        session = core._get_session()
        assert not session.closed

        await core.stop()
        assert session.closed

    async def test_request_after_stop_raises(self, make_plugin, server):
        base_url, _ = server
        core = HttpCore()
        plugin = make_plugin(core)
        await core.stop()

        with pytest.raises(HttpRequestError):
            await plugin.get_json(f"{base_url}/json")

    async def test_stop_is_idempotent(self):
        core = HttpCore()
        await core.stop()
        await core.stop()


class TestRetryPolicyMath:
    def test_constant_backoff(self):
        policy = Retry(attempts=3, backoff=Interval(seconds=2))
        assert policy.get_attempts() == 3
        assert policy.backoff_seconds_for_attempt(0) == 0.0
        assert policy.backoff_seconds_for_attempt(1) == 2.0
        assert policy.backoff_seconds_for_attempt(2) == 2.0

    def test_exponential_backoff(self):
        policy = Retry(attempts=4, backoff=Interval(seconds=1), backoff_multiplier=2.0)
        assert policy.backoff_seconds_for_attempt(1) == 1.0
        assert policy.backoff_seconds_for_attempt(2) == 2.0
        assert policy.backoff_seconds_for_attempt(3) == 4.0

    def test_max_backoff_ceiling(self):
        policy = Retry(
            attempts=5,
            backoff=Interval(seconds=1),
            backoff_multiplier=10.0,
            max_backoff=Interval(seconds=5),
        )
        assert policy.backoff_seconds_for_attempt(3) == 5.0

    def test_no_backoff_default(self):
        policy = Retry()
        assert policy.get_attempts() == 1
        assert policy.backoff_seconds_for_attempt(1) == 0.0

    def test_attempts_clamped_to_one(self):
        assert Retry(attempts=0).get_attempts() == 1
        assert Retry(attempts=-3).get_attempts() == 1
