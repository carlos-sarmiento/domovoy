# Webhooks Guide

Domovoy can receive HTTP webhooks from external services. Apps register webhook
endpoints that are exposed via the built-in web API on port 8081. Webhooks are
enabled by default but can be disabled through the `webapi` configuration in
`config.yml`.

## Configuration

Webhooks must be enabled in the `webapi` section of `config.yml` (enabled by
default):

```yaml
webapi:
  auth_token: "your-web-token"
  webhooks:
    enabled: true # default; set to false to disable webhooks
    auth_required: true # default; set false to disable bearer auth
    # auth_token: "your-webhook-token" # optional override for webhook requests
```

When `auth_required` is true, webhook requests must include
`Authorization: Bearer <token>`. Webhooks use `webapi.webhooks.auth_token` when
set, otherwise they use `webapi.auth_token`.

This **global gate** applies to every webhook endpoint uniformly. Individual
endpoints can replace it with a per-webhook auth policy — see
[Per-Webhook Authentication](#per-webhook-authentication) below.

If webhooks are disabled and an app calls `listen_webhook()`,
`DomovoyWebhooksDisabledError` is raised during initialization and the app
enters FAILED state.

## Registering a Webhook

Use `callbacks.listen_webhook()` to register a webhook endpoint:

```python
from dataclasses import dataclass
from serde import deserialize
from domovoy.applications import AppBase, EmptyAppConfig
from domovoy.applications.registration import register_app
from domovoy.plugins.callbacks.webhook_data import WebhookBody, WebhookData, WebhookResponseValue


@deserialize
@dataclass
class MyPayload(WebhookBody):
    action: str
    value: int


class MyApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        self.callbacks.listen_webhook(
            "my-endpoint",
            self.on_webhook,
            MyPayload,
        )

    async def on_webhook(self, body: MyPayload) -> None:
        self.log.info("Received: {action} = {value}", action=body.action, value=body.value)


register_app(
    app_class=MyApp,
    app_name="webhook_app",
    config=EmptyAppConfig(),
)
```

The webhook is accessible at:

```text
POST http://domovoy-host:8081/apps/webhook_app/my-endpoint
```

## Webhook Body Types

Domovoy ships five built-in body-type sentinels. Set `body_type` to one of
these to control how the incoming request body is parsed.

### JSON body (default) — `WebhookBody`

Subclass `WebhookBody` and annotate with `@deserialize` from
[pyserde](https://github.com/yukinarit/pyserde). The request body is parsed as
JSON and deserialized into your dataclass. Requires
`Content-Type: application/json` or no content-type header.

```python
from dataclasses import dataclass
from serde import deserialize
from domovoy.plugins.callbacks.webhook_data import WebhookBody


@deserialize
@dataclass
class AlertPayload(WebhookBody):
    severity: str
    message: str
    source: str | None = None
```

The request body is automatically deserialized from JSON into your dataclass.

### Form body — `FormBody`

For `application/x-www-form-urlencoded` senders (Twilio SMS, HTML forms,
some IoT devices). Subclass `FormBody` and annotate with `@deserialize`. Field
names must match the form-encoded keys exactly (case-sensitive).

Requires `Content-Type: application/x-www-form-urlencoded` (or no
content-type); any other content-type returns `415 Unsupported Media Type`.

```python
from dataclasses import dataclass
from serde import deserialize
from domovoy.plugins.callbacks.webhook_data import FormBody


@deserialize
@dataclass
class SmsPayload(FormBody):
    From: str   # Twilio capitalises field names
    Body: str


class MyApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        self.callbacks.listen_webhook("sms", self._on_sms, SmsPayload)

    async def _on_sms(self, body: SmsPayload) -> None:
        self.log.info("SMS from {from_}: {text}", from_=body.From, text=body.Body)
```

Endpoint:

```text
POST http://domovoy-host:8081/apps/my_app/sms
Content-Type: application/x-www-form-urlencoded

From=%2B1234567890&Body=Hello
```

### Plain-text body — `PlainTextBody`

For plain-text payloads (ntfy notifications, sensor readings sent as raw
strings). The body is decoded as UTF-8 and delivered as a `PlainTextBody`
instance with a `.text` attribute.

Requires `Content-Type: text/plain` (or no content-type); any other
content-type returns `415`.

```python
from domovoy.plugins.callbacks.webhook_data import PlainTextBody


class MyApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        self.callbacks.listen_webhook("note", self._on_note, PlainTextBody)

    async def _on_note(self, body: PlainTextBody) -> None:
        self.log.info("Got note: {text}", text=body.text)
```

### Raw bytes — `RawBody`

For binary payloads (file uploads, binary protocols). The raw bytes are
delivered as a `RawBody` instance with a `.data` attribute. No content-type
validation is performed.

```python
from domovoy.plugins.callbacks.webhook_data import RawBody


class MyApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        self.callbacks.listen_webhook("upload", self._on_upload, RawBody)

    async def _on_upload(self, body: RawBody) -> None:
        self.log.info("Received {n} bytes", n=len(body.data))
```

### Empty body — `EmptyBody`

Skips body parsing entirely. Query parameters, headers, and path are still
available via `WebhookData`. Primarily useful for `GET` webhooks (IP cameras,
Tasmota rules) and signal-only `POST` endpoints that carry all information in
headers or query parameters.

```python
from domovoy.plugins.callbacks.webhook_data import EmptyBody


class MyApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        self.callbacks.listen_webhook(
            "cam/motion",
            self._on_motion,
            EmptyBody,
            methods=["GET", "POST"],
        )

    async def _on_motion(self, body: EmptyBody, data: WebhookData) -> None:
        zone = data.query.get("zone", "unknown")
        self.log.info("Motion detected in zone: {zone}", zone=zone)
```

## Fire-and-Forget vs. Request-Response

Domovoy supports two webhook patterns based on the callback's return type
annotation:

### Fire-and-Forget

If the callback returns `None` (or has no return annotation), the webhook
returns `204 No Content` immediately and runs the callback asynchronously:

```python
async def on_webhook(self, body: MyPayload) -> None:
    # Runs async after 204 is returned to the caller
    self.log.info("Processing: {action}", action=body.action)
```

### Request-Response

If the callback has a non-`None` return annotation, the framework waits for the
return value and sends it as a JSON response with status `200`:

```python
async def on_webhook(self, body: MyPayload) -> WebhookResponseValue:
    result = await self.process(body)
    return {"status": "ok", "result": result}
```

`WebhookResponseValue` can be:

- A `dict` (serialized as JSON)
- A `str` (returned as-is)
- A dataclass instance (serialized as JSON)
- A `list` of any of the above

## Flexible Callback Signatures

Webhook callbacks use the same flexible parameter pattern as state and event
callbacks. Include only the parameters you need:

| Parameter | Type             | Description                                            |
| --------- | ---------------- | ------------------------------------------------------ |
| `body`    | Your WebhookBody | Deserialized request body                              |
| `data`    | `WebhookData`    | Full request metadata (path, headers, query, raw_body) |
| `headers` | `dict[str, str]` | Request headers                                        |
| `query`   | `dict[str, str]` | Query string parameters                                |
| `path`    | `str`            | Webhook path                                           |

```python
# Minimal — no parameters
async def on_webhook(self) -> None:
    pass

# Just the body
async def on_webhook(self, body: MyPayload) -> None:
    pass

# Body and headers (e.g., for authentication)
async def on_webhook(self, body: MyPayload, headers: dict[str, str]) -> None:
    auth = headers.get("Authorization", "")

# Full context
async def on_webhook(
    self,
    body: MyPayload,
    data: WebhookData,
    headers: dict[str, str],
    query: dict[str, str],
    path: str,
) -> WebhookResponseValue:
    return {"echo": body.action, "path": path}
```

## WebhookData

The `WebhookData` dataclass provides full request metadata:

```python
from domovoy.plugins.callbacks.webhook_data import WebhookData

@dataclass(frozen=True)
class WebhookData:
    path: str                  # Webhook path
    headers: dict[str, str]    # Request headers
    query: dict[str, str]      # Query string parameters
    raw_body: str              # Raw request body string
```

## GET Webhook Support

By default webhooks only accept `POST`. Pass `methods=["GET", "POST"]` (or any
subset of supported methods) to `listen_webhook` to accept additional HTTP
methods.

GET webhooks are useful for:

- IP cameras and cheap IoT firmware that fire `GET` URLs on events
- Tasmota / ESPHome rules that send sensor readings via query parameters
- Simple signal endpoints where headers and query params carry all information

Use `EmptyBody` (or any body type) with `methods=["GET"]` — no body parsing
occurs for GET requests, but query parameters, headers, and path are all
available in `WebhookData`:

```python
from domovoy.plugins.callbacks.webhook_data import EmptyBody, WebhookData


class MyApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        # Accept GET and POST; skip body parsing
        self.callbacks.listen_webhook(
            "cam/motion",
            self._on_motion,
            EmptyBody,
            methods=["GET", "POST"],
        )

        # GET only (rejects POST with 405)
        self.callbacks.listen_webhook(
            "tasmota/temp",
            self._on_temp,
            EmptyBody,
            methods=["GET"],
        )

    async def _on_motion(self, body: EmptyBody, data: WebhookData) -> None:
        zone = data.query.get("zone", "unknown")
        self.log.info("Motion in zone {zone}", zone=zone)

    async def _on_temp(self, body: EmptyBody, data: WebhookData) -> None:
        temp = data.query.get("temp")
        self.log.info("Temperature: {temp}°C", temp=temp)
```

Trigger from a Tasmota rule:

```text
# Tasmota rule: publish temperature to Domovoy via GET
Rule1 ON Tele-DS18B20#Temperature DO WebSend [192.168.1.10:8081] /apps/my_app/tasmota/temp?temp=%value% ENDON
```

Supported method values: `"GET"`, `"POST"`, `"PUT"`, `"PATCH"`, `"DELETE"`,
`"HEAD"`. Unknown method strings are silently ignored at registration time;
if all provided methods are unknown the webhook falls back to `["POST"]`.

## Error Handling

The webhook endpoint returns appropriate HTTP status codes:

| Status | Condition                                            |
| ------ | ---------------------------------------------------- |
| 200    | Request-response callback completed successfully     |
| 204    | Fire-and-forget callback accepted                    |
| 400    | Invalid body or deserialization error                |
| 401    | Per-webhook auth: token/signature missing or bad     |
| 403    | Per-webhook auth: secret unavailable (vault err)     |
| 404    | Webhook path not registered                          |
| 405    | HTTP method not in the webhook's `methods=` list     |
| 413    | Request body exceeds `max_body_bytes` limit          |
| 415    | Content-type does not match the registered body type |
| 429    | Per-path rate limit exceeded                         |
| 500    | Callback raised an exception                         |
| 503    | App is not currently running                         |

## Per-Webhook Authentication

`listen_webhook()` takes an optional `auth=` parameter. When
supplied, that policy runs **before** body deserialization and **replaces** the
global bearer gate for that specific path. All other paths still use the global
gate (if `auth_required` is true).

Three policy classes live in `domovoy.plugins.callbacks.webhook_auth`:

- `BearerToken` — `Authorization: Bearer <token>` header check
- `QueryToken` — a named query-parameter token (for senders that cannot set
  headers)
- `HmacSha256` — GitHub / Stripe-style HMAC-SHA-256 body signature

All policies accept `str | SecretRef` for the secret so vault hot-reload
rotates webhook credentials without restarting apps. All comparisons use
`hmac.compare_digest` to prevent timing attacks. The expected secret is never
included in any error response body or log line.

### BearerToken

Requires an `Authorization: Bearer <token>` header (the same header the global
gate uses, but per-path and vault-rotatable):

```python
from domovoy.plugins.callbacks.webhook_auth import BearerToken
from domovoy.core.services.secrets.secret_ref import SecretRef

class MyApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        self.callbacks.listen_webhook(
            "doorbell",
            self.on_ring,
            MyPayload,
            auth=BearerToken(SecretRef("doorbell_token")),
        )
```

A plain string also works when the token is static:

```python
auth=BearerToken("static-token-for-testing")
```

To accept a token in a non-standard header (e.g. some IoT firmware sends
`X-API-Key`):

```python
auth=BearerToken(SecretRef("iot_key"), header="X-API-Key")
```

### QueryToken

Requires a named query parameter, useful for webhook senders that cannot set
arbitrary HTTP headers:

```python
from domovoy.plugins.callbacks.webhook_auth import QueryToken

class MyApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        self.callbacks.listen_webhook(
            "sensor",
            self.on_sensor,
            SensorPayload,
            # Webhook URL: /apps/my_app/sensor?token=<secret>
            auth=QueryToken("token", SecretRef("sensor_webhook_token")),
        )
```

### HmacSha256

Verifies a GitHub / Stripe-style HMAC-SHA-256 body signature. The HMAC is
computed over the **raw request body bytes** before any JSON parsing so
body-integrity is exactly what the sender computed.

```python
from domovoy.plugins.callbacks.webhook_auth import HmacSha256

class MyApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        self.callbacks.listen_webhook(
            "github",
            self.on_push,
            PushPayload,
            auth=HmacSha256(
                secret=SecretRef("github_webhook_secret"),
                # header defaults to "X-Hub-Signature-256"
                # prefix defaults to "sha256="
            ),
        )
```

Default header is `X-Hub-Signature-256`, default prefix is `sha256=` (GitHub
and Stripe conventions). Both are configurable:

```python
# Custom header name, no prefix (bare hex digest)
auth=HmacSha256(
    secret=SecretRef("my_secret"),
    header="X-Signature",
    prefix="",
)
```

### Auth Failure Responses

Auth is checked before body deserialization. On failure the endpoint returns
immediately with a JSON body and no expected-secret leakage:

| Status | Cause                                                          |
| ------ | -------------------------------------------------------------- |
| 401    | Token/signature absent, wrong prefix, or digest mismatch       |
| 403    | Secret could not be resolved (vault not configured, wrong key) |

The 403 means the *app* is running fine but the vault secret is unavailable —
the webhook is temporarily blocked until the secret is resolvable.

### Global Gate Interplay

When a per-webhook `auth=` policy is registered:

- The global bearer gate is **bypassed** for that specific path.
- All other paths are still protected by the global gate (if
  `auth_required: true`).
- The per-webhook policy is the sole auth mechanism for its path. It is not
  composed with the global gate.

This means you can mix a globally-gated deployment with a few per-webhook
policies for paths that use a different credential (e.g. a GitHub secret instead
of the global API token).

## Per-Webhook Rate Limiting and Body-Size Caps

For webhook paths exposed to the internet (or shared with untrusted senders), you
can add two additional constraints directly on `listen_webhook()`:

- `max_body_bytes=N` — reject bodies larger than N bytes with `413 Request Entity
  Too Large`, checked **before** auth so oversized requests never reach HMAC
  computation.
- `rate_limit=RateLimit(requests=N, per=Interval(...))` — allow at most N requests
  inside the given time window, checked **after** auth (so unauthenticated requests
  do not consume slots) but **before** body deserialization. Exceeding the limit
  returns `429 Too Many Requests` with a JSON body containing `retry_after` seconds.

Rate-limit state is held in memory on the `RateLimit` instance. Because a fresh
`WebhookCallbackRegistration` is created on every app load, state resets on reload.

### Importing

```python
from domovoy.applications.types import Interval
from domovoy.plugins.callbacks.webhook_auth import RateLimit
```

### Body-size cap

```python
class MyApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        # Reject anything larger than 64 KB
        self.callbacks.listen_webhook(
            "upload",
            self._on_upload,
            RawBody,
            max_body_bytes=64_000,
        )
```

A body of exactly `max_body_bytes` bytes is still accepted (the check is
`len(body) > max_body_bytes`).

### Rate limiting

```python
class MyApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        # Allow at most 30 requests per minute on this path
        self.callbacks.listen_webhook(
            "public/ping",
            self._on_ping,
            EmptyBody,
            methods=["GET", "POST"],
            rate_limit=RateLimit(requests=30, per=Interval(minutes=1)),
        )
```

The `429` response body contains:

```json
{"error": "Too Many Requests", "retry_after": 42.3}
```

`retry_after` is in seconds; your client should wait at least that long before
retrying.

### Combining both

Both constraints can be applied together and compose with auth:

```python
from domovoy.plugins.callbacks.webhook_auth import HmacSha256, RateLimit
from domovoy.applications.types import Interval

class MyApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        self.callbacks.listen_webhook(
            "github",
            self._on_push,
            PushPayload,
            auth=HmacSha256(secret=SecretRef("github_webhook_secret")),
            max_body_bytes=25_000_000,   # 25 MB GitHub limit
            rate_limit=RateLimit(requests=100, per=Interval(hours=1)),
        )
```

Request evaluation order:

1. Method check (405)
2. Body-size check (413)
3. Auth check (401 / 403)
4. Rate-limit check (429)
5. Body parse + callback

### Decorator API

The `@on_webhook` decorator also accepts both parameters:

```python
from domovoy.applications.decorators import on_webhook
from domovoy.plugins.callbacks.webhook_auth import RateLimit
from domovoy.applications.types import Interval

class MyApp(AppBase[EmptyAppConfig]):
    @on_webhook(
        "sensor",
        max_body_bytes=4_096,
        rate_limit=RateLimit(requests=10, per=Interval(minutes=1)),
    )
    async def _on_sensor(self, body: SensorPayload) -> None:
        ...
```

## Best Practices

These patterns keep webhook handlers predictable and resilient.

### Use Typed Bodies

Always define a proper `WebhookBody` subclass rather than parsing raw JSON
manually. This gives you type safety and automatic validation:

```python
@deserialize
@dataclass
class TypedPayload(WebhookBody):
    action: str
    value: int
    metadata: dict[str, str] | None = None
```

### Guard HA Calls

If your webhook handler interacts with Home Assistant, check `is_enabled()`
first to support running without HA:

```python
async def on_webhook(self, body: MyPayload) -> None:
    if self.hass.is_enabled():
        await self.hass.fire_event("webhook_received", {"action": body.action})
```
