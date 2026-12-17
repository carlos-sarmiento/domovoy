from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol, TypeVar

from domovoy.plugins.callbacks.webhook_data import WebhookBody, WebhookData, WebhookResponseValue

TBody = TypeVar("TBody", bound=WebhookBody, contravariant=True)

WebhookReturn = WebhookResponseValue | None | Awaitable[WebhookResponseValue | None]

# Empty Callback
WebhookCallbackEmpty = Callable[[], WebhookReturn]


# Full Callback
class WebhookCallbackFull(Protocol[TBody]):
    def __call__(
        self,
        *,
        body: TBody,
        data: WebhookData,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        path: str,
    ) -> WebhookReturn: ...


# Single Parameter Callbacks
class WebhookCallbackWithBody(Protocol[TBody]):
    def __call__(self, *, body: TBody) -> WebhookReturn: ...


class WebhookCallbackWithData(Protocol):
    def __call__(self, *, data: WebhookData) -> WebhookReturn: ...


class WebhookCallbackWithHeaders(Protocol):
    def __call__(self, *, headers: Mapping[str, str]) -> WebhookReturn: ...


class WebhookCallbackWithQuery(Protocol):
    def __call__(self, *, query: Mapping[str, str]) -> WebhookReturn: ...


class WebhookCallbackWithPath(Protocol):
    def __call__(self, *, path: str) -> WebhookReturn: ...


WebhookCallbackWithSingleParam = (
    WebhookCallbackWithBody[Any]
    | WebhookCallbackWithData
    | WebhookCallbackWithHeaders
    | WebhookCallbackWithQuery
    | WebhookCallbackWithPath
)


# Two Parameter Callbacks
class WebhookCallbackWithBodyAndData(Protocol[TBody]):
    def __call__(self, *, body: TBody, data: WebhookData) -> WebhookReturn: ...


class WebhookCallbackWithBodyAndHeaders(Protocol[TBody]):
    def __call__(self, *, body: TBody, headers: Mapping[str, str]) -> WebhookReturn: ...


class WebhookCallbackWithBodyAndQuery(Protocol[TBody]):
    def __call__(self, *, body: TBody, query: Mapping[str, str]) -> WebhookReturn: ...


class WebhookCallbackWithBodyAndPath(Protocol[TBody]):
    def __call__(self, *, body: TBody, path: str) -> WebhookReturn: ...


class WebhookCallbackWithDataAndHeaders(Protocol):
    def __call__(self, *, data: WebhookData, headers: Mapping[str, str]) -> WebhookReturn: ...


class WebhookCallbackWithDataAndQuery(Protocol):
    def __call__(self, *, data: WebhookData, query: Mapping[str, str]) -> WebhookReturn: ...


class WebhookCallbackWithDataAndPath(Protocol):
    def __call__(self, *, data: WebhookData, path: str) -> WebhookReturn: ...


class WebhookCallbackWithHeadersAndQuery(Protocol):
    def __call__(self, *, headers: Mapping[str, str], query: Mapping[str, str]) -> WebhookReturn: ...


class WebhookCallbackWithHeadersAndPath(Protocol):
    def __call__(self, *, headers: Mapping[str, str], path: str) -> WebhookReturn: ...


class WebhookCallbackWithQueryAndPath(Protocol):
    def __call__(self, *, query: Mapping[str, str], path: str) -> WebhookReturn: ...


WebhookCallbackWithTwoParams = (
    WebhookCallbackWithBodyAndData[Any]
    | WebhookCallbackWithBodyAndHeaders[Any]
    | WebhookCallbackWithBodyAndQuery[Any]
    | WebhookCallbackWithBodyAndPath[Any]
    | WebhookCallbackWithDataAndHeaders
    | WebhookCallbackWithDataAndQuery
    | WebhookCallbackWithDataAndPath
    | WebhookCallbackWithHeadersAndQuery
    | WebhookCallbackWithHeadersAndPath
    | WebhookCallbackWithQueryAndPath
)


# Three Parameter Callbacks
class WebhookCallbackWithBodyAndDataAndHeaders(Protocol[TBody]):
    def __call__(
        self,
        *,
        body: TBody,
        data: WebhookData,
        headers: Mapping[str, str],
    ) -> WebhookReturn: ...


class WebhookCallbackWithBodyAndDataAndQuery(Protocol[TBody]):
    def __call__(
        self,
        *,
        body: TBody,
        data: WebhookData,
        query: Mapping[str, str],
    ) -> WebhookReturn: ...


class WebhookCallbackWithBodyAndDataAndPath(Protocol[TBody]):
    def __call__(self, *, body: TBody, data: WebhookData, path: str) -> WebhookReturn: ...


class WebhookCallbackWithBodyAndHeadersAndQuery(Protocol[TBody]):
    def __call__(
        self,
        *,
        body: TBody,
        headers: Mapping[str, str],
        query: Mapping[str, str],
    ) -> WebhookReturn: ...


class WebhookCallbackWithBodyAndHeadersAndPath(Protocol[TBody]):
    def __call__(
        self,
        *,
        body: TBody,
        headers: Mapping[str, str],
        path: str,
    ) -> WebhookReturn: ...


class WebhookCallbackWithBodyAndQueryAndPath(Protocol[TBody]):
    def __call__(self, *, body: TBody, query: Mapping[str, str], path: str) -> WebhookReturn: ...


class WebhookCallbackWithDataAndHeadersAndQuery(Protocol):
    def __call__(
        self,
        *,
        data: WebhookData,
        headers: Mapping[str, str],
        query: Mapping[str, str],
    ) -> WebhookReturn: ...


class WebhookCallbackWithDataAndHeadersAndPath(Protocol):
    def __call__(
        self,
        *,
        data: WebhookData,
        headers: Mapping[str, str],
        path: str,
    ) -> WebhookReturn: ...


class WebhookCallbackWithDataAndQueryAndPath(Protocol):
    def __call__(self, *, data: WebhookData, query: Mapping[str, str], path: str) -> WebhookReturn: ...


class WebhookCallbackWithHeadersAndQueryAndPath(Protocol):
    def __call__(
        self,
        *,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        path: str,
    ) -> WebhookReturn: ...


WebhookCallbackWithThreeParams = (
    WebhookCallbackWithBodyAndDataAndHeaders[Any]
    | WebhookCallbackWithBodyAndDataAndQuery[Any]
    | WebhookCallbackWithBodyAndDataAndPath[Any]
    | WebhookCallbackWithBodyAndHeadersAndQuery[Any]
    | WebhookCallbackWithBodyAndHeadersAndPath[Any]
    | WebhookCallbackWithBodyAndQueryAndPath[Any]
    | WebhookCallbackWithDataAndHeadersAndQuery
    | WebhookCallbackWithDataAndHeadersAndPath
    | WebhookCallbackWithDataAndQueryAndPath
    | WebhookCallbackWithHeadersAndQueryAndPath
)


# Four Parameter Callbacks
class WebhookCallbackWithBodyAndDataAndHeadersAndQuery(Protocol[TBody]):
    def __call__(
        self,
        *,
        body: TBody,
        data: WebhookData,
        headers: Mapping[str, str],
        query: Mapping[str, str],
    ) -> WebhookReturn: ...


class WebhookCallbackWithBodyAndDataAndHeadersAndPath(Protocol[TBody]):
    def __call__(
        self,
        *,
        body: TBody,
        data: WebhookData,
        headers: Mapping[str, str],
        path: str,
    ) -> WebhookReturn: ...


class WebhookCallbackWithBodyAndDataAndQueryAndPath(Protocol[TBody]):
    def __call__(
        self,
        *,
        body: TBody,
        data: WebhookData,
        query: Mapping[str, str],
        path: str,
    ) -> WebhookReturn: ...


class WebhookCallbackWithBodyAndHeadersAndQueryAndPath(Protocol[TBody]):
    def __call__(
        self,
        *,
        body: TBody,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        path: str,
    ) -> WebhookReturn: ...


class WebhookCallbackWithDataAndHeadersAndQueryAndPath(Protocol):
    def __call__(
        self,
        *,
        data: WebhookData,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        path: str,
    ) -> WebhookReturn: ...


WebhookCallbackWithFourParams = (
    WebhookCallbackWithBodyAndDataAndHeadersAndQuery[Any]
    | WebhookCallbackWithBodyAndDataAndHeadersAndPath[Any]
    | WebhookCallbackWithBodyAndDataAndQueryAndPath[Any]
    | WebhookCallbackWithBodyAndHeadersAndQueryAndPath[Any]
    | WebhookCallbackWithDataAndHeadersAndQueryAndPath
)


WebhookCallback = (
    WebhookCallbackFull[Any]
    | WebhookCallbackWithFourParams
    | WebhookCallbackWithThreeParams
    | WebhookCallbackWithTwoParams
    | WebhookCallbackWithSingleParam
    | WebhookCallbackEmpty
)
