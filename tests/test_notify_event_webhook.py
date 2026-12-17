"""Event webhook notify channel tests.

The event hub is a rule-based notification router: Domovoy publishes one
``notification/notify`` event and hub rules decide where it lands (phone
push, speech, chat, alert events).  Everything below runs
against a real aiohttp server standing in for an event hub.

Covered:

- payload golden test: category, event_type, key, message, occurred_at, data.*
- event_id is a fresh UUIDv7 per send, and honoured when supplied
- priority maps onto a 1-5 scale
- speak is omitted when None and carried when set (True and False)
- bearer token from a plain string and from a vault SecretRef (hot rotation)
- the hub URL may itself be vaulted
- bounded retry: transient 5xx retried, deterministic 4xx not
- failures raise NotifyError with channel/provider/status and never the token
- config validation for {type: event_webhook} and channel introspection
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from domovoy.core.configuration import NotifyConfig
from domovoy.core.services.http import HttpCore
from domovoy.core.services.notify import NotifyCore, NotifyError, Priority
from domovoy.core.services.notify import providers as providers_module
from domovoy.core.services.notify.providers import (
    EVENT_WEBHOOK_CATEGORY,
    EVENT_WEBHOOK_EVENT_TYPE,
    _EVENT_WEBHOOK_PRIORITY_MAP,
    _EVENT_WEBHOOK_RETRY,
    _EVENT_WEBHOOK_TIMEOUT,
)
from domovoy.core.services.secrets.secret_ref import SecretRef
from domovoy.plugins.notify import NotifyPlugin

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from domovoy.core.app_infra import AppWrapper

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class _CapturedRequest:
    """Snapshot of what the fake event hub endpoint received."""

    def __init__(self) -> None:
        self.path: str | None = None
        self.headers: dict[str, str] = {}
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
async def event_server() -> AsyncIterator[tuple[str, _CapturedRequest, dict[str, Any]]]:
    """Stand in for an event hub.

    Only ``POST /v1/events`` exists, which is the whole provider ingest
    surface Domovoy touches.  ``behavior["statuses"]`` is consumed one entry
    per request so a test can script "fail once, then accept"; once down to
    one entry it repeats.
    """
    captured = _CapturedRequest()
    behavior: dict[str, Any] = {"statuses": [200]}

    async def _ingest(request: web.Request) -> web.Response:
        captured.hits += 1
        captured.path = request.path
        captured.headers = dict(request.headers)
        body = await request.read()
        captured.json = await request.json() if body else None
        statuses: list[int] = behavior["statuses"]
        status = statuses.pop(0) if len(statuses) > 1 else statuses[0]
        if status != 200:
            return web.json_response({"error": "rejected"}, status=status)
        # The hub answers 2xx for both an accepted and a duplicate event_id.
        return web.json_response({"status": "accepted"})

    app = web.Application()
    app.router.add_post("/v1/events", _ingest)
    # Reused by one test that proves a non-event_webhook channel ignores speak=.
    app.router.add_post("/bot{token}/sendMessage", _ingest)
    server = TestServer(app)
    await server.start_server()
    base_url = f"http://{server.host}:{server.port}"
    try:
        yield base_url, captured, behavior
    finally:
        await server.close()


def _event_webhook_config(
    base_url: Any,
    *,
    token: Any = None,
    default: str | None = "event_webhook",
) -> NotifyConfig:
    """Build a ``notify:`` config holding a single event_webhook channel."""
    channel: dict[str, Any] = {"type": "event_webhook", "url": base_url}
    channel["token"] = "provider-token" if token is None else token
    return NotifyConfig(default=default, channels={"event_webhook": channel})


def _make_plugin(make_app_wrapper: Callable[..., AppWrapper], core: NotifyCore) -> NotifyPlugin:
    wrapper = make_app_wrapper()
    plugin = NotifyPlugin("notify", wrapper, core)
    plugin.prepare()
    return plugin


# ---------------------------------------------------------------------------
# Payload shape (the wire contract hub rules are written against)
# ---------------------------------------------------------------------------


class TestEventWebhookPayload:
    async def test_minimal_send_posts_notification_notify_event(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = event_server
        core = NotifyCore(_event_webhook_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("Sump pump running!")

        assert captured.path == "/v1/events"
        assert captured.json["category"] == EVENT_WEBHOOK_CATEGORY
        assert captured.json["event_type"] == EVENT_WEBHOOK_EVENT_TYPE
        assert captured.json["message"] == "Sump pump running!"
        # The event key is the calling app, which is what rules route on.
        assert captured.json["key"] == {"type": "source", "value": "test_app"}
        assert captured.json["data"] == {"tags": [], "priority": 3}
        assert captured.headers["Authorization"] == "Bearer provider-token"

    async def test_title_tags_priority_and_speak_are_carried_in_data(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = event_server
        core = NotifyCore(_event_webhook_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send(
            "Washer finished",
            channel="event_webhook",
            title="Laundry",
            priority=Priority.HIGH,
            tags=["home"],
            speak=True,
        )

        assert captured.json["data"] == {
            "tags": ["home"],
            "priority": 4,
            "title": "Laundry",
            "speak": True,
        }

    async def test_speak_false_is_distinguished_from_omitted(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        """``speak=False`` must reach the hub; only ``None`` means no opinion."""
        base_url, captured, _ = event_server
        core = NotifyCore(_event_webhook_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("Silent push", speak=False)
        assert captured.json["data"]["speak"] is False

        await plugin.send("Rule decides", speak=None)
        assert "speak" not in captured.json["data"]

    @pytest.mark.parametrize(("priority", "expected"), list(_EVENT_WEBHOOK_PRIORITY_MAP.items()))
    async def test_priority_maps_onto_1_to_5(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
        priority: Priority,
        expected: int,
    ) -> None:
        base_url, captured, _ = event_server
        core = NotifyCore(_event_webhook_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("msg", priority=priority)

        assert captured.json["data"]["priority"] == expected
        assert 1 <= expected <= 5

    async def test_event_id_is_a_fresh_uuid7_per_send(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = event_server
        core = NotifyCore(_event_webhook_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("first")
        first = captured.json["event_id"]
        await plugin.send("second")
        second = captured.json["event_id"]

        assert uuid.UUID(first).version == 7
        assert uuid.UUID(second).version == 7
        assert first != second

    async def test_occurred_at_is_utc_iso8601(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = event_server
        core = NotifyCore(_event_webhook_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("timed")

        parsed = datetime.fromisoformat(captured.json["occurred_at"])
        offset = parsed.utcoffset()
        assert offset is not None
        assert offset.total_seconds() == 0
        assert abs((datetime.now(UTC) - parsed).total_seconds()) < 120

    async def test_other_providers_ignore_speak(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """speak= on a non-event_webhook channel must not raise and must not leak anywhere."""
        base_url, captured, _ = event_server
        import domovoy.core.services.notify.providers as providers_mod  # noqa: PLC0415

        monkeypatch.setattr(providers_mod, "_TELEGRAM_API_BASE", base_url)
        config = NotifyConfig(
            default="tg",
            channels={"tg": {"type": "telegram", "bot_token": "123:abc", "chat_id": 42}},
        )
        core = NotifyCore(config, http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("plain message", channel="tg", speak=True)

        assert captured.path == "/bot123:abc/sendMessage"
        assert captured.json == {"chat_id": 42, "text": "plain message"}


# ---------------------------------------------------------------------------
# Credentials and configuration
# ---------------------------------------------------------------------------


class TestEventWebhookCredentials:
    async def test_secret_ref_token_resolves_at_send_time(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = event_server
        vault = {"event_webhook_token": "tok-v1"}
        ref = SecretRef("event_webhook_token")
        ref._bind(lambda key: vault[key])  # noqa: SLF001

        core = NotifyCore(_event_webhook_config(base_url, token=ref), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("first")
        assert captured.headers["Authorization"] == "Bearer tok-v1"

        vault["event_webhook_token"] = "tok-v2"
        await plugin.send("second")
        assert captured.headers["Authorization"] == "Bearer tok-v2"

    async def test_vaulted_url_and_token_from_config_mapping_form(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        """{secret: <key>} works for url as well as token, resolved at send time."""
        base_url, captured, _ = event_server
        config = NotifyConfig(
            default="event_webhook",
            channels={
                "event_webhook": {
                    "type": "event_webhook",
                    "url": {"secret": "event_webhook_url"},
                    "token": {"secret": "event_webhook_token"},
                }
            },
        )
        core = NotifyCore(config, http_core)

        from domovoy.core.services.secrets.vault import _bind_secret_refs  # noqa: PLC0415

        vault = {"event_webhook_url": base_url, "event_webhook_token": "tok-from-vault"}

        class _FakeVault:
            def get(self, key: str) -> str:
                return vault[key]

        _bind_secret_refs(core, _FakeVault(), set())  # type: ignore[arg-type]
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("vaulted")

        assert captured.path == "/v1/events"
        assert captured.headers["Authorization"] == "Bearer tok-from-vault"

    async def test_trailing_slash_in_url_is_normalised(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, _ = event_server
        core = NotifyCore(_event_webhook_config(base_url + "/"), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("msg")

        assert captured.path == "/v1/events"

    @pytest.mark.parametrize("missing", ["url", "token"])
    def test_missing_required_field_fails_fast(self, missing: str) -> None:
        channel: dict[str, Any] = {"type": "event_webhook", "url": "https://events.example.com", "token": "t"}
        del channel[missing]
        with pytest.raises(ValueError, match=missing):
            NotifyCore(NotifyConfig(channels={"event_webhook": channel}), HttpCore())

    def test_event_webhook_is_an_accepted_channel_type(self) -> None:
        NotifyConfig(channels={"event_webhook": {"type": "event_webhook", "url": "https://h", "token": "t"}}).validate()

    def test_unknown_channel_type_is_still_rejected(self) -> None:
        with pytest.raises(ValueError, match="is not valid"):
            NotifyConfig(channels={"x": {"type": "carrier-pigeon"}}).validate()

    async def test_channel_introspection_helpers(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        """Apps fall back to a legacy path when the event_webhook channel is absent."""
        base_url, _, _ = event_server
        core = NotifyCore(_event_webhook_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        assert plugin.get_channel_names() == ["event_webhook"]
        assert plugin.has_channel("event_webhook") is True
        assert plugin.has_channel("ntfy") is False


# ---------------------------------------------------------------------------
# Failure handling: bounded, logged, and credential-safe
# ---------------------------------------------------------------------------


class TestEventWebhookFailures:
    async def test_transient_failure_is_retried_then_accepted(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, behavior = event_server
        behavior["statuses"] = [503, 200]
        core = NotifyCore(_event_webhook_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        await plugin.send("retried")

        assert captured.hits == 2

    async def test_client_error_is_not_retried(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, captured, behavior = event_server
        behavior["statuses"] = [400, 200]
        core = NotifyCore(_event_webhook_config(base_url), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(NotifyError):
            await plugin.send("rejected")

        assert captured.hits == 1

    async def test_error_carries_channel_provider_status_and_no_token(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        base_url, _, behavior = event_server
        behavior["statuses"] = [500]
        core = NotifyCore(_event_webhook_config(base_url, token="super-secret-token"), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(NotifyError) as excinfo:
            await plugin.send("msg")

        error = excinfo.value
        assert error.channel == "event_webhook"
        assert error.provider == "event_webhook"
        assert error.status == 500
        assert "super-secret-token" not in str(error)

    async def test_unreachable_hub_raises_notify_error(
        self,
        http_core: HttpCore,
        make_app_wrapper: Callable[..., AppWrapper],
    ) -> None:
        """An unreachable hub is an error, not a hang, and never a crash."""
        core = NotifyCore(_event_webhook_config("http://127.0.0.1:1"), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(NotifyError) as excinfo:
            await plugin.send("msg")

        assert excinfo.value.status is None

    async def test_hub_url_is_redacted_from_error_and_log(
        self,
        http_core: HttpCore,
        event_server: tuple[str, _CapturedRequest, dict[str, Any]],
        make_app_wrapper: Callable[..., AppWrapper],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The hub URL can be a vault secret, so neither the error nor the log may carry it."""
        base_url, _, behavior = event_server
        behavior["statuses"] = [500]
        logged: list[str] = []
        monkeypatch.setattr(
            providers_module._logger,
            "warning",
            lambda msg, **kwargs: logged.append(msg.format(**kwargs)),
        )
        core = NotifyCore(_event_webhook_config(base_url + "/"), http_core)
        plugin = _make_plugin(make_app_wrapper, core)

        with pytest.raises(NotifyError) as excinfo:
            await plugin.send("msg")

        assert base_url not in str(excinfo.value)
        assert "<event_webhook_url>" in str(excinfo.value)
        assert logged
        assert all(base_url not in line for line in logged)

    def test_retry_and_timeout_stay_bounded(self) -> None:
        """Publishing runs inside an app callback, so the worst case must stay short."""
        assert _EVENT_WEBHOOK_RETRY.get_attempts() <= 3
        assert _EVENT_WEBHOOK_TIMEOUT.total_seconds() <= 5
