from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, TypeVar

from multidict import CIMultiDictProxy
from serde import from_dict

from domovoy.core.services.http.exceptions import HttpRequestError, make_body_snippet

if TYPE_CHECKING:
    from collections.abc import Mapping

T = TypeVar("T")


class HttpResponse:
    """An eagerly-read HTTP response returned by the ``self.http`` plugin.

    The body is read into memory *before* the response is handed back so that
    the shared engine-level ``aiohttp.ClientSession`` connection is released
    immediately and never held across app code. This keeps apps from leaking
    connections on the shared session. Streaming/large-download use cases are a
    deliberate future extension (e.g. ICS fetch); for now everything is
    buffered, which is correct for the JSON/notify/poll workloads this plugin
    targets.
    """

    __slots__ = ("_body", "headers", "method", "status", "url")

    def __init__(
        self,
        *,
        status: int,
        headers: CIMultiDictProxy[str] | Mapping[str, str],
        body: bytes,
        method: str,
        url: str,
    ) -> None:
        self.status = status
        self.headers = headers
        self._body = body
        self.method = method
        self.url = url

    @property
    def content(self) -> bytes:
        """The raw response body as bytes."""
        return self._body

    def text(self, encoding: str = "utf-8", *, errors_ok: bool = False) -> str:
        """Decode the response body as text.

        Args:
            encoding: The text encoding to use.
            errors_ok: When True, undecodable bytes are replaced instead of
                raising. Used for building error-message snippets where a decode
                failure must not mask the original HTTP failure.

        """
        return self._body.decode(encoding, errors="replace" if errors_ok else "strict")

    def json(self) -> Any:  # noqa: ANN401
        """Parse the response body as JSON into plain Python objects."""
        try:
            return json.loads(self._body or b"null")
        except json.JSONDecodeError as e:
            message = f"response body is not valid JSON: {e}"
            raise HttpRequestError(
                message,
                method=self.method,
                url=self.url,
                status=self.status,
                body_snippet=make_body_snippet(self.text(errors_ok=True)),
            ) from e

    def parse(self, into: type[T]) -> T:
        """Deserialize the JSON response body into a pyserde dataclass.

        Args:
            into: A pyserde ``@deserialize`` dataclass type.

        Returns:
            An instance of ``into`` populated from the response body.

        Raises:
            HttpRequestError: If the body is not valid JSON or does not match the
                target dataclass shape.

        """
        data = self.json()
        try:
            return from_dict(into, data)
        except Exception as e:
            message = f"response body did not match {into.__name__}: {e}"
            raise HttpRequestError(
                message,
                method=self.method,
                url=self.url,
                status=self.status,
                body_snippet=make_body_snippet(self.text(errors_ok=True)),
            ) from e

    def is_success(self) -> bool:
        """Return True for 2xx status codes."""
        success_floor = 200
        success_ceiling = 300
        return success_floor <= self.status < success_ceiling
