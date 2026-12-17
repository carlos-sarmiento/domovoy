from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, Protocol

from multidict import MultiMapping


class WebhookBody:
    """Base class for all webhook body types.

    Subclass this with your own fields and apply @deserialize from pyserde.
    The request body is parsed as JSON and deserialized into your subclass.
    """


class FormBody:
    """Base class for ``application/x-www-form-urlencoded`` webhook bodies.

    Subclass this with your own fields and apply ``@deserialize`` from
    pyserde.  The URL-encoded form fields are parsed and deserialized into
    your subclass.  Requires ``Content-Type: application/x-www-form-urlencoded``
    (case-insensitive match); any other content type returns ``415``.

    Example::

        from dataclasses import dataclass
        from serde import deserialize
        from domovoy.plugins.callbacks.webhook_data import FormBody

        @deserialize
        @dataclass
        class SmsPayload(FormBody):
            From: str
            Body: str

        self.callbacks.listen_webhook("sms", self._on_sms, body_type=SmsPayload)
    """


class PlainTextBody:
    """Marker type for plain-text webhook bodies.

    When used as ``body_type``, the request body is read as UTF-8 text and
    delivered to the callback as a :class:`PlainTextBody` instance with a
    single ``text`` attribute.  Requires ``Content-Type: text/plain``
    (case-insensitive prefix match); any other content type returns ``415``.

    Example::

        self.callbacks.listen_webhook("note", self._on_note, body_type=PlainTextBody)

        async def _on_note(self, body: PlainTextBody) -> None:
            self.log.info("Got note: {text}", text=body.text)
    """

    def __init__(self, text: str) -> None:
        self.text = text

    def __repr__(self) -> str:
        return f"PlainTextBody(text={self.text!r})"


class RawBody:
    """Marker type for raw binary webhook bodies.

    When used as ``body_type``, the request body is delivered as-is (bytes) in
    the ``data`` attribute.  No content-type validation is performed.

    Example::

        self.callbacks.listen_webhook("upload", self._on_upload, body_type=RawBody)

        async def _on_upload(self, body: RawBody) -> None:
            self.log.info("Received {n} bytes", n=len(body.data))
    """

    def __init__(self, data: bytes) -> None:
        self.data = data

    def __repr__(self) -> str:
        return f"RawBody(len={len(self.data)})"


class EmptyBody:
    """Marker type for webhooks that carry no meaningful body.

    When used as ``body_type``, body parsing is skipped entirely.  Query
    parameters, headers, and path are still available via ``WebhookData``.
    Primarily useful for ``GET`` webhooks (IP cameras, Tasmota rules, etc.)
    and idempotent ``POST`` signals that carry all information in headers or
    query params.

    Example::

        self.callbacks.listen_webhook(
            "cam/motion",
            self._on_motion,
            body_type=EmptyBody,
            methods=["GET", "POST"],
        )
    """

    def __init__(self) -> None:
        pass


@dataclass(frozen=True)
class WebhookData:
    path: str
    headers: MultiMapping[str]
    query: MultiMapping[str]
    raw_body: bytes


class DataclassInstance(Protocol):
    __dataclass_fields__: ClassVar[dict[str, Any]]


@dataclass(frozen=True)
class WebhookRawResponse:
    body: bytes
    content_type: str


WebhookResponseValue = (
    DataclassInstance | dict[str, Any] | str | Sequence[str | dict[str, Any] | DataclassInstance] | WebhookRawResponse
)

# Content-type constants used by the body-parsing logic in callback_register.
_CONTENT_TYPE_JSON = "application/json"
_CONTENT_TYPE_FORM = "application/x-www-form-urlencoded"
_CONTENT_TYPE_TEXT = "text/plain"

# Union of all accepted body-type classes for type-checking purposes.
# ``body_type`` parameters may be any of these or ``None`` (bare WebhookBody).
AnyWebhookBodyType = type[WebhookBody] | type[FormBody] | type[PlainTextBody] | type[RawBody] | type[EmptyBody]

# Union of all possible parsed body instances.
AnyWebhookBody = WebhookBody | FormBody | PlainTextBody | RawBody | EmptyBody
