"""LLM plugin (``self.llm``) tests.

Covers, with a real aiohttp test server standing in for each provider:

- Anthropic request payload golden test (model, max_tokens, messages, system)
- Anthropic auth headers (x-api-key, anthropic-version)
- OpenAI request payload golden test (model, messages, max_tokens)
- OpenAI auth header (Authorization: Bearer)
- Ollama: same as OpenAI shape, no auth header, custom base_url
- ``complete()`` happy path for all three providers
- ``extract()`` parses model JSON output into a dataclass
- ``extract()`` strips markdown code fences before parsing
- ``extract()`` raises LlmError on malformed JSON from model
- ``extract()`` raises LlmError on pyserde deserialization failure
- SecretRef api_key resolved at call time (vault rotation)
- ``{secret: key}`` dict coercion into SecretRef
- No-config error: LlmError raised when no ``llm:`` block is set
- LlmError never leaks credential values
- HTTP error from provider raises LlmError
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from serde import deserialize

from domovoy.core.configuration import LlmConfig
from domovoy.core.services.http import HttpCore
from domovoy.core.services.llm import LlmCore, LlmError
from domovoy.core.services.secrets.secret_ref import SecretRef
from domovoy.plugins.llm import LlmPlugin

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from domovoy.core.app_infra import AppWrapper

# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


class _CapturedRequest:
    """Snapshot of what the fake provider endpoint received."""

    def __init__(self) -> None:
        self.path: str | None = None
        self.headers: dict[str, str] = {}
        self.body: bytes = b""
        self.json: Any = None
        self.hits: int = 0


def _provider_app(captured: _CapturedRequest, behavior: dict[str, Any]) -> web.Application:
    """Build a minimal aiohttp app that captures one request and optionally errors."""

    async def _handle(request: web.Request) -> web.Response:
        captured.hits += 1
        captured.path = request.path
        captured.headers = dict(request.headers)
        captured.body = await request.read()
        if captured.body:
            captured.json = json.loads(captured.body)

        status = behavior.get("status", 200)
        if status != 200:
            return web.Response(status=status, body=b'{"error":"bad request"}', content_type="application/json")

        response_body = behavior.get("response")
        return web.Response(body=json.dumps(response_body).encode(), content_type="application/json")

    app = web.Application()
    app.router.add_post("/{path_tail:.*}", _handle)
    return app


@pytest.fixture
async def http_core() -> AsyncIterator[HttpCore]:
    core = HttpCore()
    try:
        yield core
    finally:
        await core.stop()


@pytest.fixture
async def anthropic_server() -> AsyncIterator[tuple[str, _CapturedRequest, dict[str, Any]]]:
    captured = _CapturedRequest()
    behavior: dict[str, Any] = {
        "status": 200,
        "response": {
            "content": [{"type": "text", "text": "Hello from Anthropic!"}],
            "stop_reason": "end_turn",
        },
    }
    app = _provider_app(captured, behavior)
    server = TestServer(app)
    await server.start_server()
    base_url = f"http://{server.host}:{server.port}"
    try:
        yield base_url, captured, behavior
    finally:
        await server.close()


@pytest.fixture
async def openai_server() -> AsyncIterator[tuple[str, _CapturedRequest, dict[str, Any]]]:
    captured = _CapturedRequest()
    behavior: dict[str, Any] = {
        "status": 200,
        "response": {
            "choices": [{"message": {"role": "assistant", "content": "Hello from OpenAI!"}}],
        },
    }
    app = _provider_app(captured, behavior)
    server = TestServer(app)
    await server.start_server()
    base_url = f"http://{server.host}:{server.port}"
    try:
        yield base_url, captured, behavior
    finally:
        await server.close()


def _make_plugin(
    make_app_wrapper: Callable[..., AppWrapper],
    core: LlmCore | None,
) -> LlmPlugin:
    wrapper = make_app_wrapper()
    plugin = LlmPlugin("llm", wrapper, core)
    plugin.prepare()
    return plugin


# ---------------------------------------------------------------------------
# Dataclass used by extract() tests
# ---------------------------------------------------------------------------


@deserialize
@dataclass
class _WeatherReport:
    city: str
    temp_c: float
    condition: str


@deserialize
@dataclass
class _SchemaSample:
    city: str
    temp_c: float
    count: int
    active: bool
    note: str | None = None


class TestJsonSchemaHint:
    """Audit M-LLM: schema hint must carry field types even under
    ``from __future__ import annotations`` (where ``f.type`` is a string)."""

    def test_field_types_are_resolved_not_empty(self) -> None:
        from domovoy.core.services.llm.core import _json_schema_hint

        schema = _json_schema_hint(_SchemaSample)
        props = schema["properties"]
        assert props["city"] == {"type": "string"}
        assert props["temp_c"] == {"type": "number"}
        assert props["count"] == {"type": "integer"}
        assert props["active"] == {"type": "boolean"}
        # Optional[str] resolves to string and is not required.
        assert props["note"] == {"type": "string"}
        assert set(schema["required"]) == {"city", "temp_c", "count", "active"}


# ---------------------------------------------------------------------------
# Anthropic provider — payload golden tests and happy path
# ---------------------------------------------------------------------------


class TestAnthropicProvider:
    def _config(self, base_url: str, api_key: Any = "test-anthropic-key") -> LlmConfig:
        return LlmConfig(
            provider="anthropic",
            model="claude-haiku-4-5",
            api_key=api_key,
            base_url=base_url,
        )

    async def test_complete_posts_to_messages_endpoint(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = anthropic_server
        core = LlmCore(self._config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        result = await plugin.complete("Say hello")

        assert result == "Hello from Anthropic!"
        assert captured.path == "/v1/messages"
        assert captured.hits == 1

    async def test_request_payload_shape(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = anthropic_server
        core = LlmCore(self._config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.complete("Say hello", max_tokens=512)

        assert captured.json["model"] == "claude-haiku-4-5"
        assert captured.json["max_tokens"] == 512
        assert captured.json["messages"] == [{"role": "user", "content": "Say hello"}]
        assert "system" not in captured.json

    async def test_system_prompt_included_when_provided(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = anthropic_server
        core = LlmCore(self._config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.complete("Say hello", system="You are a pirate.")

        assert captured.json["system"] == "You are a pirate."

    async def test_auth_headers(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = anthropic_server
        core = LlmCore(self._config(base_url, api_key="sk-ant-secret"), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.complete("Hi")

        assert captured.headers["x-api-key"] == "sk-ant-secret"
        assert captured.headers["anthropic-version"] == "2023-06-01"
        assert "Authorization" not in captured.headers

    async def test_secretref_api_key_resolved_at_call_time(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        """SecretRef.value must be read at send time, not at construction time."""
        base_url, captured, _ = anthropic_server
        ref = SecretRef("anthropic_key")
        ref._bind(lambda _key: "resolved-secret-key")  # noqa: SLF001

        core = LlmCore(self._config(base_url, api_key=ref), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.complete("Hi")

        assert captured.headers["x-api-key"] == "resolved-secret-key"

    async def test_dict_api_key_coerced_to_secretref(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        """{secret: <key>} dict form coerced to SecretRef."""
        base_url, captured, _ = anthropic_server
        config = LlmConfig(
            provider="anthropic",
            model="claude-haiku-4-5",
            api_key={"secret": "vault_key"},
            base_url=base_url,
        )
        # Bind the vault lookup so the SecretRef resolves
        from domovoy.core.services.secrets.vault import bind_secret_refs  # noqa: PLC0415

        class _FakeVault:
            def get(self, key: str) -> str:
                return f"vault-{key}"

            @property
            def is_available(self) -> bool:
                return True

        core = LlmCore(config, http_core)
        bind_secret_refs(core, _FakeVault())  # type: ignore[arg-type]
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.complete("Hi")

        assert captured.headers["x-api-key"] == "vault-vault_key"

    async def test_http_error_raises_llm_error(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, _, behavior = anthropic_server
        behavior["status"] = 401
        core = LlmCore(self._config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(LlmError) as exc_info:
            await plugin.complete("Hi")

        assert exc_info.value.provider == "anthropic"
        # Credential value must NOT appear in the error message
        assert "test-anthropic-key" not in str(exc_info.value)

    async def test_llm_error_never_leaks_api_key(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, _, behavior = anthropic_server
        behavior["status"] = 500
        core = LlmCore(self._config(base_url, api_key="super-secret-key-9999"), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(LlmError) as exc_info:
            await plugin.complete("Hi")

        assert "super-secret-key-9999" not in str(exc_info.value)
        assert "super-secret-key-9999" not in repr(exc_info.value)


# ---------------------------------------------------------------------------
# OpenAI provider — payload golden tests and happy path
# ---------------------------------------------------------------------------


class TestOpenAIProvider:
    def _config(self, base_url: str, api_key: str = "sk-openai-key") -> LlmConfig:
        return LlmConfig(
            provider="openai",
            model="gpt-4o-mini",
            api_key=api_key,
            base_url=base_url,
        )

    async def test_complete_happy_path(
        self,
        http_core: HttpCore,
        openai_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = openai_server
        core = LlmCore(self._config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        result = await plugin.complete("Say hello")

        assert result == "Hello from OpenAI!"
        assert captured.path == "/v1/chat/completions"

    async def test_request_payload_shape(
        self,
        http_core: HttpCore,
        openai_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = openai_server
        core = LlmCore(self._config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.complete("Say hello", max_tokens=256)

        assert captured.json["model"] == "gpt-4o-mini"
        assert captured.json["max_tokens"] == 256
        assert captured.json["messages"] == [{"role": "user", "content": "Say hello"}]

    async def test_system_prompt_added_as_system_message(
        self,
        http_core: HttpCore,
        openai_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = openai_server
        core = LlmCore(self._config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.complete("Say hello", system="Be concise.")

        messages = captured.json["messages"]
        assert messages[0] == {"role": "system", "content": "Be concise."}
        assert messages[1] == {"role": "user", "content": "Say hello"}

    async def test_auth_header_bearer(
        self,
        http_core: HttpCore,
        openai_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = openai_server
        core = LlmCore(self._config(base_url, api_key="sk-real-openai-key"), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.complete("Hi")

        assert captured.headers["Authorization"] == "Bearer sk-real-openai-key"
        assert "x-api-key" not in captured.headers

    async def test_http_error_raises_llm_error(
        self,
        http_core: HttpCore,
        openai_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, _, behavior = openai_server
        behavior["status"] = 429
        core = LlmCore(self._config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(LlmError) as exc_info:
            await plugin.complete("Hi")

        assert exc_info.value.provider == "openai"


# ---------------------------------------------------------------------------
# Ollama provider — same shape, custom base_url, no auth
# ---------------------------------------------------------------------------


class TestOllamaProvider:
    def _config(self, base_url: str) -> LlmConfig:
        return LlmConfig(
            provider="ollama",
            model="llama3.2",
            base_url=base_url,
        )

    async def test_complete_happy_path(
        self,
        http_core: HttpCore,
        openai_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        """Ollama uses the same OpenAI-compatible fixture."""
        base_url, captured, behavior = openai_server
        behavior["response"]["choices"][0]["message"]["content"] = "Hello from Ollama!"
        core = LlmCore(self._config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        result = await plugin.complete("Say hello")

        assert result == "Hello from Ollama!"
        assert captured.path == "/v1/chat/completions"

    async def test_no_auth_header_for_ollama(
        self,
        http_core: HttpCore,
        openai_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = openai_server
        core = LlmCore(self._config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.complete("Hi")

        assert "Authorization" not in captured.headers

    async def test_request_payload_shape(
        self,
        http_core: HttpCore,
        openai_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = openai_server
        core = LlmCore(self._config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.complete("Say hello", max_tokens=128)

        assert captured.json["model"] == "llama3.2"
        assert captured.json["max_tokens"] == 128
        assert captured.json["messages"] == [{"role": "user", "content": "Say hello"}]


# ---------------------------------------------------------------------------
# extract() — structured extraction
# ---------------------------------------------------------------------------


class TestExtract:
    def _anthropic_config(self, base_url: str) -> LlmConfig:
        return LlmConfig(
            provider="anthropic",
            model="claude-haiku-4-5",
            api_key="test-key",
            base_url=base_url,
        )

    def _make_anthropic_server_with_json_response(
        self,
        captured: _CapturedRequest,
        behavior: dict[str, Any],
        json_str: str,
    ) -> None:
        """Override the response text in the anthropic fixture."""
        behavior["response"]["content"][0]["text"] = json_str

    async def test_extract_parses_into_dataclass(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, behavior = anthropic_server
        self._make_anthropic_server_with_json_response(
            captured, behavior, '{"city": "London", "temp_c": 12.5, "condition": "cloudy"}'
        )
        core = LlmCore(self._anthropic_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        report = await plugin.extract("London: 12.5°C, cloudy", into=_WeatherReport)

        assert isinstance(report, _WeatherReport)
        assert report.city == "London"
        assert report.temp_c == 12.5
        assert report.condition == "cloudy"

    async def test_extract_schema_included_in_prompt(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        """The system prompt sent to the model must contain the schema."""
        base_url, captured, behavior = anthropic_server
        self._make_anthropic_server_with_json_response(
            captured, behavior, '{"city": "X", "temp_c": 0.0, "condition": "sunny"}'
        )
        core = LlmCore(self._anthropic_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.extract("X: 0°C, sunny", into=_WeatherReport)

        system_prompt = captured.json["system"]
        assert "city" in system_prompt
        assert "temp_c" in system_prompt
        assert "condition" in system_prompt

    async def test_extract_custom_instructions_appended(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, behavior = anthropic_server
        self._make_anthropic_server_with_json_response(
            captured, behavior, '{"city": "Paris", "temp_c": 18.0, "condition": "sunny"}'
        )
        core = LlmCore(self._anthropic_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.extract("Paris: 18°C, sunny", into=_WeatherReport, instructions="Use Celsius.")

        system_prompt = captured.json["system"]
        assert "Use Celsius." in system_prompt

    async def test_extract_strips_markdown_fences(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        """Model wrapped JSON in ```json ... ``` fences — extract() should still work."""
        base_url, captured, behavior = anthropic_server
        fenced = '```json\n{"city": "Berlin", "temp_c": 5.0, "condition": "snowy"}\n```'
        self._make_anthropic_server_with_json_response(captured, behavior, fenced)
        core = LlmCore(self._anthropic_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        report = await plugin.extract("Berlin: 5°C, snowy", into=_WeatherReport)

        assert report.city == "Berlin"
        assert report.condition == "snowy"

    async def test_extract_malformed_json_raises_llm_error(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, behavior = anthropic_server
        self._make_anthropic_server_with_json_response(captured, behavior, "I cannot extract that, sorry.")
        core = LlmCore(self._anthropic_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(LlmError) as exc_info:
            await plugin.extract("some text", into=_WeatherReport)

        assert exc_info.value.provider == "anthropic"
        assert "not valid JSON" in str(exc_info.value).lower() or "JSON" in str(exc_info.value)

    async def test_extract_wrong_type_raises_llm_error(
        self,
        http_core: HttpCore,
        anthropic_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        """Valid JSON but wrong types in object → pyserde error → LlmError."""
        base_url, captured, behavior = anthropic_server
        # temp_c is a float field but we send a string value
        self._make_anthropic_server_with_json_response(
            captured, behavior, '{"city": "Oslo", "temp_c": "not-a-number", "condition": "cold"}'
        )
        core = LlmCore(self._anthropic_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(LlmError) as exc_info:
            await plugin.extract("Oslo: cold", into=_WeatherReport)

        assert exc_info.value.provider == "anthropic"


# ---------------------------------------------------------------------------
# No-config / plugin-unavailable paths
# ---------------------------------------------------------------------------


class TestNoConfig:
    async def test_complete_raises_llm_error_when_no_core(
        self,
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        """``self.llm.complete()`` raises LlmError when llm block is absent."""
        plugin = _make_plugin(make_app_wrapper, None)

        with pytest.raises(LlmError) as exc_info:
            await plugin.complete("Hi")

        assert "not configured" in str(exc_info.value).lower()
        assert exc_info.value.provider == "<none>"

    async def test_extract_raises_llm_error_when_no_core(
        self,
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        plugin = _make_plugin(make_app_wrapper, None)

        with pytest.raises(LlmError) as exc_info:
            await plugin.extract("some text", into=_WeatherReport)

        assert exc_info.value.provider == "<none>"


# ---------------------------------------------------------------------------
# LlmConfig validation
# ---------------------------------------------------------------------------


class TestLlmConfigValidation:
    def test_invalid_provider_raises_value_error(self) -> None:
        config = LlmConfig(provider="gemini", model="gemini-2", api_key="key")
        with pytest.raises(ValueError, match="not valid"):
            config.validate()

    def test_anthropic_without_api_key_raises_value_error(self) -> None:
        config = LlmConfig(provider="anthropic", model="claude-haiku-4-5")
        with pytest.raises(ValueError, match="api_key is required"):
            config.validate()

    def test_openai_without_api_key_raises_value_error(self) -> None:
        config = LlmConfig(provider="openai", model="gpt-4o")
        with pytest.raises(ValueError, match="api_key is required"):
            config.validate()

    def test_ollama_without_api_key_is_valid(self) -> None:
        config = LlmConfig(provider="ollama", model="llama3.2")
        config.validate()  # must not raise

    def test_invalid_api_key_type_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="expected a string"):
            LlmCore(
                LlmConfig(provider="anthropic", model="m", api_key=["not", "a", "string"]),
                HttpCore(),
            )


# ---------------------------------------------------------------------------
# LlmError repr / provider attribute
# ---------------------------------------------------------------------------


class TestLlmError:
    def test_repr_shows_provider(self) -> None:
        err = LlmError("something went wrong", provider="anthropic")
        assert "anthropic" in repr(err)

    def test_provider_attribute(self) -> None:
        err = LlmError("failed", provider="openai")
        assert err.provider == "openai"

    def test_message_accessible_via_args(self) -> None:
        err = LlmError("the message", provider="ollama")
        assert err.args[0] == "the message"
