from __future__ import annotations

from typing import TYPE_CHECKING, Any, TypeVar

from serde import to_dict

from domovoy.core.services.http.auth import HttpAuth, SecretValue, resolve_auth_argument
from domovoy.core.services.http.core import HttpCore
from domovoy.core.services.http.response import HttpResponse
from domovoy.plugins.plugins import AppPlugin

if TYPE_CHECKING:
    from collections.abc import Mapping

    from domovoy.applications.types import Interval, Retry
    from domovoy.core.app_infra import AppWrapper

T = TypeVar("T")


class HttpPlugin(AppPlugin):
    """App-facing outbound HTTP plugin (``self.http``).

    Wraps the engine-owned shared session so apps make typed async HTTP calls
    without managing sessions or blocking the event loop. Per-app default headers
    and default auth can be set once via :meth:`set_defaults` (typically in an
    app's ``initialize``) and are merged into every request.

    All failures — non-2xx status, connection errors, timeouts — raise
    :class:`~domovoy.core.services.http.exceptions.HttpRequestError`, which
    carries the status and a bounded body snippet so callback exception
    instrumentation logs them usefully.
    """

    __http: HttpCore
    __default_headers: dict[str, str]
    __default_auth: HttpAuth | None

    def __init__(
        self,
        name: str,
        wrapper: AppWrapper,
        http_core: HttpCore,
    ) -> None:
        super().__init__(name, wrapper)
        self.__http = http_core
        self.__default_headers = {}
        self.__default_auth = None

    def set_defaults(
        self,
        *,
        headers: Mapping[str, str] | None = None,
        bearer: SecretValue | None = None,
        auth: HttpAuth | None = None,
    ) -> None:
        """Set per-app default headers and/or auth applied to every request.

        Later per-request ``headers`` are merged on top of the defaults, and a
        per-request ``bearer``/``auth`` overrides the default auth.
        """
        if headers is not None:
            self.__default_headers = dict(headers)
        resolved = resolve_auth_argument(bearer, auth)
        if resolved is not None:
            self.__default_auth = resolved

    def __merge_headers(self, headers: Mapping[str, str] | None) -> dict[str, str] | None:
        if not self.__default_headers and not headers:
            return None
        merged = dict(self.__default_headers)
        if headers:
            merged.update(headers)
        return merged

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        data: bytes | str | None = None,
        json: Any = None,  # noqa: ANN401
        bearer: SecretValue | None = None,
        auth: HttpAuth | None = None,
        timeout: Interval | None = None,  # noqa: ASYNC109
        retries: Retry | None = None,
    ) -> HttpResponse:
        """Perform an HTTP request and return the raw :class:`HttpResponse`.

        This is the escape hatch: use it for non-JSON bodies, streaming-style
        downloads (ICS, etc.), or when you need response headers/status directly.
        For JSON APIs prefer :meth:`get_json` / :meth:`post_json`.
        """
        resolved_auth = resolve_auth_argument(bearer, auth) or self.__default_auth
        return await self.__http.request(
            method,
            url,
            params=params,
            headers=self.__merge_headers(headers),
            data=data,
            json=json,
            auth=resolved_auth,
            timeout=timeout,
            retries=retries,
        )

    async def get_json(
        self,
        url: str,
        *,
        into: type[T] | None = None,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        bearer: SecretValue | None = None,
        auth: HttpAuth | None = None,
        timeout: Interval | None = None,  # noqa: ASYNC109
        retries: Retry | None = None,
    ) -> Any:  # noqa: ANN401
        """GET a URL and parse the JSON response.

        When ``into`` is a pyserde ``@deserialize`` dataclass, the response is
        deserialized into it and returned typed. Otherwise plain Python objects
        (dict/list/...) are returned.
        """
        response = await self.request(
            "GET",
            url,
            params=params,
            headers=headers,
            bearer=bearer,
            auth=auth,
            timeout=timeout,
            retries=retries,
        )
        if into is None:
            return response.json()
        return response.parse(into)

    async def post_json(
        self,
        url: str,
        *,
        body: Any = None,  # noqa: ANN401
        into: type[T] | None = None,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        bearer: SecretValue | None = None,
        auth: HttpAuth | None = None,
        timeout: Interval | None = None,  # noqa: ASYNC109
        retries: Retry | None = None,
    ) -> Any:  # noqa: ANN401
        """POST a JSON body and parse the JSON response.

        ``body`` may be a pyserde ``@serialize`` dataclass (serialized via
        ``to_dict``), a plain dict/list, or ``None``. When ``into`` is a pyserde
        dataclass the response is deserialized into it; otherwise plain Python
        objects are returned. When the response has no body, ``None`` is returned.
        """
        json_body = self.__to_json_body(body)
        response = await self.request(
            "POST",
            url,
            params=params,
            headers=headers,
            json=json_body,
            bearer=bearer,
            auth=auth,
            timeout=timeout,
            retries=retries,
        )
        if not response.content:
            return None
        if into is None:
            return response.json()
        return response.parse(into)

    @staticmethod
    def __to_json_body(body: Any) -> Any:  # noqa: ANN401
        if body is None:
            return None
        if isinstance(body, dict | list):
            return body
        # Assume a pyserde @serialize dataclass; to_dict raises for unsupported
        # types, which surfaces as a normal app error at call time.
        return to_dict(body)
