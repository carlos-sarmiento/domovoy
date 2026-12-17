"""Notification plugin (`self.notify`) tests.

Covers, with a real aiohttp test server standing in for each provider:

- ntfy payload shape golden tests (body, headers, priority/tags/click mapping)
- ntfy bearer token placement (plain string and SecretRef, resolved at send time)
- Telegram sendMessage payload shape (chat_id, text, title/urgent composition)
- Pushover messages.json payload shape (priority mapping, emergency retry/expire)
- default channel vs named channel routing
- SecretRef resolution at send time (vault rotation without restart)
- failure paths: NotifyError carries channel + provider + status, never tokens
- config validation (unknown provider, missing fields, bad default)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from domovoy.core.configuration import NotifyConfig
from domovoy.core.services.http import HttpCore
from domovoy.core.services.notify import NotifyCore, NotifyError, Priority
from domovoy.core.services.secrets.secret_ref import SecretRef
from domovoy.plugins.notify import NotifyPlugin

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from domovoy.core.app_infra import AppWrapper

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class _CapturedRequest:
    """Snapshot of what a provider endpoint received."""

    def __init__(self) -> None:
        self.path: str | None = None
        self.headers: dict[str, str] = {}
        self.body: bytes = b""
        self.json: Any = None
        self.hits: int = 0


@pytest.fixture
async def http_core() -> AsyncIterator[HttpCore]:
    core = HttpCore()
    try:
        yield core
    finally:
        await core.stop()


@pytest.fixture
async def provider_server() -> AsyncIterator[tuple[str, _CapturedRequest, dict[str, int]]]:
    """One aiohttp server that can play ntfy, Telegram, and Pushover.

    Routes:
    - ``POST /{topic}`` (catch-all, ntfy style) — but explicit routes first:
    - ``POST /bot{token}/sendMessage`` (Telegram)
    - ``POST /1/messages.json`` (Pushover)

    ``behavior['status']`` forces a specific response status (default 200).
    """
    captured = _CapturedRequest()
    behavior = {"status": 200}

    async def _capture(request: web.Request) -> web.Response:
        captured.hits += 1
        captured.path = request.path
        captured.headers = dict(request.headers)
        captured.body = await request.read()
        if request.content_type == "application/json" and captured.body:
            import json as _json

            captured.json = _json.loads(captured.body)
        if behavior["status"] != 200:
            return web.Response(status=behavior["status"], text='{"error": "provider rejected"}')
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_post("/1/messages.json", _capture)
    app.router.add_post("/bot{token}/sendMessage", _capture)
    app.router.add_post("/{topic}", _capture)

    server = TestServer(app)
    await server.start_server()
    base_url = f"http://{server.host}:{server.port}"
    try:
        yield base_url, captured, behavior
    finally:
        await server.close()


def _ntfy_config(base_url: str, *, token: Any = None, default: str | None = "phone") -> NotifyConfig:
    channel: dict[str, Any] = {"type": "ntfy", "url": base_url, "topic": "alerts-topic"}
    if token is not None:
        channel["token"] = token
    return NotifyConfig(default=default, channels={"phone": channel})


def _make_plugin(
    make_app_wrapper: Callable[..., AppWrapper],
    core: NotifyCore,
) -> NotifyPlugin:
    wrapper = make_app_wrapper()
    plugin = NotifyPlugin("notify", wrapper, core)
    plugin.prepare()
    return plugin


# ---------------------------------------------------------------------------
# ntfy provider — payload golden tests
# ---------------------------------------------------------------------------


class TestNtfyProvider:
    async def test_minimal_send_posts_message_to_topic(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = provider_server
        core = NotifyCore(_ntfy_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("Sump pump running!")

        assert captured.path == "/alerts-topic"
        assert captured.body == b"Sump pump running!"
        assert captured.headers["X-Priority"] == "default"
        assert "X-Title" not in captured.headers
        assert "X-Tags" not in captured.headers
        assert "X-Click" not in captured.headers
        assert "Authorization" not in captured.headers

    async def test_full_send_maps_title_priority_tags_click(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = provider_server
        core = NotifyCore(_ntfy_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send(
            "Water leak!",
            title="ALERT",
            priority=Priority.URGENT,
            tags=["warning", "rotating_light"],
            click="https://home.example/leak",
        )

        assert captured.body == b"Water leak!"
        assert captured.headers["X-Title"] == "ALERT"
        assert captured.headers["X-Priority"] == "urgent"
        assert captured.headers["X-Tags"] == "warning,rotating_light"
        assert captured.headers["X-Click"] == "https://home.example/leak"

    @pytest.mark.parametrize(
        ("priority", "expected"),
        [
            (Priority.MIN, "min"),
            (Priority.LOW, "low"),
            (Priority.DEFAULT, "default"),
            (Priority.HIGH, "high"),
            (Priority.URGENT, "urgent"),
        ],
    )
    async def test_priority_mapping(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
        priority: Priority,
        expected: str,
    ) -> None:
        base_url, captured, _ = provider_server
        core = NotifyCore(_ntfy_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("msg", priority=priority)

        assert captured.headers["X-Priority"] == expected

    async def test_plain_string_token_becomes_bearer_header(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = provider_server
        core = NotifyCore(_ntfy_config(base_url, token="tk-plain-123"), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("authenticated message")

        assert captured.headers["Authorization"] == "Bearer tk-plain-123"

    async def test_secret_ref_token_resolved_at_send_time(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = provider_server
        vault: dict[str, str] = {"ntfy_token": "tk-secret-v1"}
        ref = SecretRef("ntfy_token")
        ref._bind(lambda key: vault[key])  # noqa: SLF001

        core = NotifyCore(_ntfy_config(base_url, token=ref), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("first")
        assert captured.headers["Authorization"] == "Bearer tk-secret-v1"

        # Rotate the vault value — next send picks it up without any rebuild.
        vault["ntfy_token"] = "tk-secret-v2"
        await plugin.send("second")
        assert captured.headers["Authorization"] == "Bearer tk-secret-v2"

    async def test_secret_mapping_form_coerced_to_secret_ref(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        """The config.yml mapping form {secret: key} becomes a SecretRef."""
        base_url, captured, _ = provider_server
        core = NotifyCore(_ntfy_config(base_url, token={"secret": "ntfy_token"}), http_core)

        # Bind exactly like the engine does (bind_secret_refs walks __dict__).
        from domovoy.core.services.secrets.vault import _bind_secret_refs  # noqa: PLC0415

        class _FakeVault:
            def get(self, key: str) -> str:
                assert key == "ntfy_token"
                return "tk-from-vault"

        _bind_secret_refs(core, _FakeVault(), set())  # type: ignore[arg-type]

        plugin = _make_plugin(make_app_wrapper, core)
        await plugin.send("vault message")
        assert captured.headers["Authorization"] == "Bearer tk-from-vault"

    async def test_url_trailing_slash_normalized(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = provider_server
        core = NotifyCore(_ntfy_config(base_url + "/"), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("msg")

        assert captured.path == "/alerts-topic"


# ---------------------------------------------------------------------------
# Telegram provider
# ---------------------------------------------------------------------------


class TestTelegramProvider:
    @pytest.fixture
    def patched_telegram_url(
        self,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[str, _CapturedRequest, dict[str, int]]:
        """Redirect the Telegram API base URL to the local test server."""
        base_url, captured, behavior = provider_server
        import domovoy.core.services.notify.providers as providers_mod

        monkeypatch.setattr(providers_mod, "_TELEGRAM_API_BASE", base_url)
        return base_url, captured, behavior

    async def test_send_message_payload_shape(
        self,
        http_core: HttpCore,
        patched_telegram_url: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        _, captured, _ = patched_telegram_url
        config = NotifyConfig(
            default="tg",
            channels={"tg": {"type": "telegram", "bot_token": "123:abc", "chat_id": 42}},
        )
        core = NotifyCore(config, http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("Garage left open")

        assert captured.path == "/bot123:abc/sendMessage"
        assert captured.json == {"chat_id": 42, "text": "Garage left open"}

    async def test_title_becomes_bold_markdown_header(
        self,
        http_core: HttpCore,
        patched_telegram_url: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        _, captured, _ = patched_telegram_url
        config = NotifyConfig(
            default="tg",
            channels={"tg": {"type": "telegram", "bot_token": "123:abc", "chat_id": 42}},
        )
        core = NotifyCore(config, http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("body text", title="Heads Up")

        assert captured.json["text"] == "*Heads Up*\nbody text"
        assert captured.json["parse_mode"] == "MarkdownV2"

    async def test_urgent_priority_prepends_marker(
        self,
        http_core: HttpCore,
        patched_telegram_url: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        _, captured, _ = patched_telegram_url
        config = NotifyConfig(
            default="tg",
            channels={"tg": {"type": "telegram", "bot_token": "123:abc", "chat_id": 42}},
        )
        core = NotifyCore(config, http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("Water leak!", priority=Priority.URGENT)

        assert captured.json["text"] == "URGENT: Water leak!"

    async def test_bot_token_secret_ref_resolved_at_send_time(
        self,
        http_core: HttpCore,
        patched_telegram_url: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        _, captured, _ = patched_telegram_url
        ref = SecretRef("tg_bot")
        ref._bind(lambda _key: "999:zzz")  # noqa: SLF001
        config = NotifyConfig(
            default="tg",
            channels={"tg": {"type": "telegram", "bot_token": ref, "chat_id": "7"}},
        )
        core = NotifyCore(config, http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("hello")

        assert captured.path == "/bot999:zzz/sendMessage"
        assert captured.json["chat_id"] == "7"

    async def test_telegram_failure_raises_notify_error_without_token(
        self,
        http_core: HttpCore,
        patched_telegram_url: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        _, _, behavior = patched_telegram_url
        behavior["status"] = 403
        config = NotifyConfig(
            default="tg",
            channels={"tg": {"type": "telegram", "bot_token": "SECRET-BOT-TOKEN", "chat_id": 42}},
        )
        core = NotifyCore(config, http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(NotifyError) as exc_info:
            await plugin.send("will fail")

        err = exc_info.value
        assert err.channel == "tg"
        assert err.provider == "telegram"
        assert err.status == 403
        assert "SECRET-BOT-TOKEN" not in str(err)


# ---------------------------------------------------------------------------
# Pushover provider
# ---------------------------------------------------------------------------


class TestPushoverProvider:
    @pytest.fixture
    def patched_pushover_url(
        self,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[str, _CapturedRequest, dict[str, int]]:
        base_url, captured, behavior = provider_server
        import domovoy.core.services.notify.providers as providers_mod

        monkeypatch.setattr(providers_mod, "_PUSHOVER_MESSAGES_URL", f"{base_url}/1/messages.json")
        return base_url, captured, behavior

    def _config(self, user_key: Any = "uk-1", api_token: Any = "at-1") -> NotifyConfig:  # noqa: S107
        return NotifyConfig(
            default="po",
            channels={"po": {"type": "pushover", "user_key": user_key, "api_token": api_token}},
        )

    async def test_payload_shape(
        self,
        http_core: HttpCore,
        patched_pushover_url: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        _, captured, _ = patched_pushover_url
        core = NotifyCore(self._config(), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("Dryer done", title="Laundry")

        assert captured.path == "/1/messages.json"
        assert captured.json == {
            "token": "at-1",
            "user": "uk-1",
            "message": "Dryer done",
            "priority": 0,
            "title": "Laundry",
        }

    @pytest.mark.parametrize(
        ("priority", "expected"),
        [
            (Priority.MIN, -2),
            (Priority.LOW, -1),
            (Priority.DEFAULT, 0),
            (Priority.HIGH, 1),
            (Priority.URGENT, 2),
        ],
    )
    async def test_priority_mapping(
        self,
        http_core: HttpCore,
        patched_pushover_url: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
        priority: Priority,
        expected: int,
    ) -> None:
        _, captured, _ = patched_pushover_url
        core = NotifyCore(self._config(), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("msg", priority=priority)

        assert captured.json["priority"] == expected

    async def test_urgent_priority_adds_retry_and_expire(
        self,
        http_core: HttpCore,
        patched_pushover_url: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        _, captured, _ = patched_pushover_url
        core = NotifyCore(self._config(), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("EMERGENCY", priority=Priority.URGENT)

        assert captured.json["priority"] == 2
        assert captured.json["retry"] == 30
        assert captured.json["expire"] == 3600

    async def test_non_urgent_has_no_retry_expire(
        self,
        http_core: HttpCore,
        patched_pushover_url: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        _, captured, _ = patched_pushover_url
        core = NotifyCore(self._config(), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("regular", priority=Priority.HIGH)

        assert "retry" not in captured.json
        assert "expire" not in captured.json

    async def test_secret_refs_resolved_at_send_time(
        self,
        http_core: HttpCore,
        patched_pushover_url: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        _, captured, _ = patched_pushover_url
        user_ref = SecretRef("po_user")
        user_ref._bind(lambda _key: "uk-vault")  # noqa: SLF001
        token_ref = SecretRef("po_token")
        token_ref._bind(lambda _key: "at-vault")  # noqa: SLF001

        core = NotifyCore(self._config(user_key=user_ref, api_token=token_ref), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("from vault")

        assert captured.json["user"] == "uk-vault"
        assert captured.json["token"] == "at-vault"

    async def test_failure_carries_provider_and_status_without_keys(
        self,
        http_core: HttpCore,
        patched_pushover_url: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        _, _, behavior = patched_pushover_url
        behavior["status"] = 401
        core = NotifyCore(self._config(user_key="USER-KEY-XYZ", api_token="API-TOKEN-XYZ"), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(NotifyError) as exc_info:
            await plugin.send("will fail")

        err = exc_info.value
        assert err.channel == "po"
        assert err.provider == "pushover"
        assert err.status == 401
        assert "USER-KEY-XYZ" not in str(err)
        assert "API-TOKEN-XYZ" not in str(err)


# ---------------------------------------------------------------------------
# Channel routing — default vs named
# ---------------------------------------------------------------------------


class TestChannelRouting:
    async def test_default_channel_used_when_none_given(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = provider_server
        config = NotifyConfig(
            default="phone",
            channels={
                "phone": {"type": "ntfy", "url": base_url, "topic": "default-topic"},
                "other": {"type": "ntfy", "url": base_url, "topic": "other-topic"},
            },
        )
        core = NotifyCore(config, http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("goes to default")

        assert captured.path == "/default-topic"

    async def test_named_channel_overrides_default(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = provider_server
        config = NotifyConfig(
            default="phone",
            channels={
                "phone": {"type": "ntfy", "url": base_url, "topic": "default-topic"},
                "other": {"type": "ntfy", "url": base_url, "topic": "other-topic"},
            },
        )
        core = NotifyCore(config, http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("goes to other", channel="other")

        assert captured.path == "/other-topic"

    async def test_no_channel_and_no_default_raises(
        self,
        http_core: HttpCore,
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        config = NotifyConfig(
            default=None,
            channels={"phone": {"type": "ntfy", "url": "http://x", "topic": "t"}},
        )
        core = NotifyCore(config, http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(NotifyError, match="no default channel"):
            await plugin.send("nowhere to go")

    async def test_unknown_channel_raises_with_known_channels(
        self,
        http_core: HttpCore,
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        config = NotifyConfig(
            default="phone",
            channels={"phone": {"type": "ntfy", "url": "http://x", "topic": "t"}},
        )
        core = NotifyCore(config, http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(NotifyError, match="'missing' is not configured"):
            await plugin.send("bad channel", channel="missing")

    async def test_channel_introspection_helpers(self, http_core: HttpCore) -> None:
        config = NotifyConfig(
            default="b",
            channels={
                "b": {"type": "ntfy", "url": "http://x", "topic": "t"},
                "a": {"type": "telegram", "bot_token": "1:a", "chat_id": 1},
            },
        )
        core = NotifyCore(config, http_core)

        assert core.get_channel_names() == ["a", "b"]
        assert core.get_default_channel() == "b"


# ---------------------------------------------------------------------------
# ntfy failure paths
# ---------------------------------------------------------------------------


class TestNtfyFailures:
    async def test_provider_error_raises_notify_error_with_status(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, _, behavior = provider_server
        behavior["status"] = 500
        core = NotifyCore(_ntfy_config(base_url, token="tk-secret-visible?"), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(NotifyError) as exc_info:
            await plugin.send("boom")

        err = exc_info.value
        assert err.channel == "phone"
        assert err.provider == "ntfy"
        assert err.status == 500
        assert "tk-secret-visible?" not in str(err)

    async def test_connection_error_raises_notify_error_status_none(
        self,
        http_core: HttpCore,
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        # Point at a port that is not listening.
        config = _ntfy_config("http://127.0.0.1:1")
        core = NotifyCore(config, http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(NotifyError) as exc_info:
            await plugin.send("unreachable")

        err = exc_info.value
        assert err.provider == "ntfy"
        assert err.status is None


# ---------------------------------------------------------------------------
# Config parsing and validation
# ---------------------------------------------------------------------------


class TestNotifyConfig:
    def test_defaults_empty(self) -> None:
        config = NotifyConfig()
        assert config.default is None
        assert config.channels == {}
        config.validate()  # no channels, no default -> valid

    def test_yaml_roundtrip(self) -> None:
        from serde.yaml import from_yaml

        yaml_text = """
default: phone
channels:
  phone:
    type: ntfy
    url: https://ntfy.sh
    topic: my-topic
    token: { secret: ntfy_token }
  tg:
    type: telegram
    bot_token: plain-token
    chat_id: 12345
"""
        config = from_yaml(NotifyConfig, yaml_text)
        assert config.default == "phone"
        assert config.channels["phone"]["type"] == "ntfy"
        assert config.channels["phone"]["token"] == {"secret": "ntfy_token"}
        assert config.channels["tg"]["chat_id"] == 12345
        config.validate()

    def test_default_must_match_a_channel(self) -> None:
        config = NotifyConfig(default="missing", channels={"phone": {"type": "ntfy"}})
        with pytest.raises(ValueError, match=r"notify\.default"):
            config.validate()

    def test_unknown_provider_type_rejected(self) -> None:
        config = NotifyConfig(channels={"x": {"type": "smoke-signals"}})
        with pytest.raises(ValueError, match="smoke-signals"):
            config.validate()

    def test_missing_type_rejected(self) -> None:
        config = NotifyConfig(channels={"x": {"url": "http://x"}})
        with pytest.raises(ValueError, match=r"notify\.channels\.x\.type"):
            config.validate()


class TestNotifyCoreConstruction:
    def test_ntfy_requires_url_and_topic(self, http_core: HttpCore) -> None:
        config = NotifyConfig(channels={"n": {"type": "ntfy", "url": "http://x"}})
        with pytest.raises(ValueError, match="require 'url' and 'topic'"):
            NotifyCore(config, http_core)

    def test_telegram_requires_bot_token_and_chat_id(self, http_core: HttpCore) -> None:
        config = NotifyConfig(channels={"t": {"type": "telegram", "chat_id": 1}})
        with pytest.raises(ValueError, match="require 'bot_token' and 'chat_id'"):
            NotifyCore(config, http_core)

    def test_pushover_requires_user_key_and_api_token(self, http_core: HttpCore) -> None:
        config = NotifyConfig(channels={"p": {"type": "pushover", "user_key": "u"}})
        with pytest.raises(ValueError, match="require 'user_key' and 'api_token'"):
            NotifyCore(config, http_core)

    def test_unknown_provider_type_raises(self, http_core: HttpCore) -> None:
        config = NotifyConfig(channels={"x": {"type": "carrier-pigeon"}})
        with pytest.raises(ValueError, match="carrier-pigeon"):
            NotifyCore(config, http_core)

    def test_non_mapping_channel_raises(self, http_core: HttpCore) -> None:
        config = NotifyConfig(channels={"x": "just-a-string"})
        with pytest.raises(TypeError, match="expected a mapping"):
            NotifyCore(config, http_core)

    def test_bad_secret_shape_raises(self, http_core: HttpCore) -> None:
        config = NotifyConfig(
            channels={"n": {"type": "ntfy", "url": "http://x", "topic": "t", "token": ["not", "valid"]}},
        )
        with pytest.raises(ValueError, match=r"notify\.channels\.n\.token"):
            NotifyCore(config, http_core)


# ---------------------------------------------------------------------------
# MainConfig integration
# ---------------------------------------------------------------------------


class TestMainConfigIntegration:
    def test_main_config_default_notify_is_empty(self) -> None:
        from serde.yaml import from_yaml

        from domovoy.core.configuration import MainConfig

        yaml_text = """
app_suffix: _apps
timezone: UTC
app_path: /tmp/apps
install_pip_dependencies: false
"""
        config = from_yaml(MainConfig, yaml_text)
        assert config.notify.default is None
        assert config.notify.channels == {}

    def test_main_config_parses_notify_block(self) -> None:
        from serde.yaml import from_yaml

        from domovoy.core.configuration import MainConfig

        yaml_text = """
app_suffix: _apps
timezone: UTC
app_path: /tmp/apps
install_pip_dependencies: false
notify:
  default: phone
  channels:
    phone:
      type: ntfy
      url: https://ntfy.sh
      topic: my-topic
"""
        config = from_yaml(MainConfig, yaml_text)
        assert config.notify.default == "phone"
        assert config.notify.channels["phone"]["topic"] == "my-topic"
        config.notify.validate()


# ---------------------------------------------------------------------------
# Quiet hours + actions
# ---------------------------------------------------------------------------


def _ntfy_quiet_config(base_url: str, *, start: str, end: str) -> NotifyConfig:
    return NotifyConfig(
        default="phone",
        channels={"phone": {"type": "ntfy", "url": base_url, "topic": "alerts-topic"}},
        quiet_hours={"start": start, "end": end},
    )


@pytest.fixture
def _utc_main_config() -> Any:
    """Set a minimal UTC main config so TimeBetween's config-tz lookup works."""
    from serde.yaml import from_yaml

    from domovoy.core import configuration as _config_mod

    previous = _config_mod._main_config
    cfg = from_yaml(
        _config_mod.MainConfig,
        "app_suffix: _apps\ntimezone: UTC\napp_path: ./apps\ninstall_pip_dependencies: false\n",
    )
    _config_mod._override_main_config(cfg)
    yield cfg
    _config_mod._main_config = previous


class TestQuietHoursAndActions:
    async def test_no_quiet_hours_sends_non_urgent(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = provider_server
        core = NotifyCore(_ntfy_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("hi", urgent=False)
        assert captured.hits == 1

    @pytest.mark.usefixtures("_utc_main_config")
    async def test_quiet_hours_suppresses_non_urgent_but_not_urgent(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        import datetime as dt

        from domovoy.plugins.callbacks.conditions import _get_config_tz

        now = dt.datetime.now(tz=_get_config_tz())
        if (now.hour == 23 and now.minute >= 50) or (now.hour == 0 and now.minute < 10):
            pytest.skip("too close to midnight for a non-wrapping window")

        start = (now - dt.timedelta(minutes=5)).strftime("%H:%M")
        end = (now + dt.timedelta(minutes=5)).strftime("%H:%M")
        core = NotifyCore(_ntfy_quiet_config(base_url=provider_server[0], start=start, end=end), http_core)
        _, captured, _ = provider_server
        plugin = _make_plugin(make_app_wrapper, core)

        # Non-urgent inside quiet hours is suppressed (no HTTP request).
        await plugin.send("quiet", urgent=False)
        assert captured.hits == 0

        # Urgent always sends, even inside quiet hours.
        await plugin.send("loud", urgent=True)
        assert captured.hits == 1

    @pytest.mark.usefixtures("_utc_main_config")
    async def test_quiet_hours_outside_window_sends(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        import datetime as dt

        from domovoy.plugins.callbacks.conditions import _get_config_tz

        now = dt.datetime.now(tz=_get_config_tz())
        start = (now + dt.timedelta(hours=1)).strftime("%H:%M")
        end = (now + dt.timedelta(hours=2)).strftime("%H:%M")
        core = NotifyCore(_ntfy_quiet_config(base_url=provider_server[0], start=start, end=end), http_core)
        _, captured, _ = provider_server
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("hello", urgent=False)
        assert captured.hits == 1

    async def test_actions_raise_not_implemented(
        self,
        http_core: HttpCore,
        provider_server: tuple[str, _CapturedRequest, dict[str, int]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        from domovoy.plugins.notify import NotifyAction

        base_url, captured, _ = provider_server
        core = NotifyCore(_ntfy_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(NotImplementedError):
            await plugin.send("x", actions=[NotifyAction("Close", "close_garage")])
        # And nothing was delivered.
        assert captured.hits == 0

    def test_get_quiet_hours_none_and_tuple(self, http_core: HttpCore) -> None:
        assert NotifyCore(_ntfy_config("http://x"), http_core).get_quiet_hours() is None
        core = NotifyCore(_ntfy_quiet_config("http://x", start="22:00", end="06:00"), http_core)
        assert core.get_quiet_hours() == ("22:00", "06:00")

    def test_validate_rejects_incomplete_quiet_hours(self) -> None:
        cfg = NotifyConfig(
            default="phone",
            channels={"phone": {"type": "ntfy", "url": "http://x", "topic": "t"}},
            quiet_hours={"start": "22:00"},
        )
        with pytest.raises(ValueError, match="quiet_hours"):
            cfg.validate()
