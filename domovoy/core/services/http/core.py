from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import aiohttp

from domovoy.applications.types import Interval, Retry
from domovoy.core.configuration import get_main_config
from domovoy.core.logging import get_logger
from domovoy.core.services.http.auth import HttpAuth
from domovoy.core.services.http.exceptions import HttpRequestError, make_body_snippet
from domovoy.core.services.http.response import HttpResponse

if TYPE_CHECKING:
    from collections.abc import Mapping

_logger = get_logger(__name__)

# Default request timeout applied when a caller does not pass one. Chosen to be
# generous enough for slow local devices (inverters, NAS) but bounded so a hung
# endpoint cannot wedge an app forever.
_DEFAULT_TIMEOUT = Interval(seconds=30)


class HttpCore:
    """Engine-owned owner of the shared ``aiohttp.ClientSession``.

    One session is shared across every app. It is created lazily on first use
    (so a session is only opened when an app actually makes a request) and closed
    exactly once on engine shutdown. Apps never see or manage the session,
    which means hot reload cannot leak or double-close it.
    """

    __session: aiohttp.ClientSession | None
    __closed: bool

    def __init__(self) -> None:
        self.__session = None
        self.__closed = False

    def _get_session(self) -> aiohttp.ClientSession:
        if self.__closed:
            msg = "HTTP service has been shut down; no further requests are allowed."
            raise HttpRequestError(msg, method="-", url="-")

        if self.__session is None or self.__session.closed:
            # No default timeout on the session: per-request timeouts are applied
            # explicitly on each call so callers get exact control.
            self.__session = aiohttp.ClientSession()
        return self.__session

    async def stop(self) -> None:
        """Close the shared session. Idempotent; safe to call on engine shutdown."""
        self.__closed = True
        if self.__session is not None and not self.__session.closed:
            await self.__session.close()
        self.__session = None

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        data: bytes | str | None = None,
        json: Any = None,  # noqa: ANN401
        auth: HttpAuth | None = None,
        timeout: Interval | None = None,  # noqa: ASYNC109
        retries: Retry | None = None,
    ) -> HttpResponse:
        """Perform an HTTP request against the shared session with retry/backoff.

        The body is read fully before returning so the connection is released.
        Non-2xx responses raise :class:`HttpRequestError` carrying the status and
        a bounded body snippet. Connection failures and timeouts also raise
        :class:`HttpRequestError` (with ``status=None``), retried per ``retries``.
        """
        method = method.upper()

        # Dry-run guard — skip non-GET requests and return a
        # synthetic 200 response so callers that check status don't crash.
        # Safely fall back to False when config is unavailable (test isolation).
        try:
            _dry_run = get_main_config().dry_run
        except Exception:  # pylint: disable=broad-except
            _dry_run = False
        if _dry_run and method != "GET":
            _logger.info(
                "DRY-RUN: would send HTTP {method} {url}",
                method=method,
                url=url,
            )
            return HttpResponse(status=200, headers={}, body=b"", method=method, url=url)

        effective_timeout = (timeout or _DEFAULT_TIMEOUT).total_seconds()
        retry_policy = retries or Retry()
        attempts = retry_policy.get_attempts()

        # Build the header set once; auth is (re)applied per attempt so SecretRef
        # rotation is picked up across retries too.
        base_headers: dict[str, str] = dict(headers) if headers else {}

        last_error: HttpRequestError | None = None

        for attempt_index in range(attempts):
            wait_seconds = retry_policy.backoff_seconds_for_attempt(attempt_index)
            if wait_seconds > 0:
                await asyncio.sleep(wait_seconds)

            request_headers = dict(base_headers)
            if auth is not None:
                auth.apply_headers(request_headers)

            try:
                return await self.__do_single_request(
                    method,
                    url,
                    params=params,
                    headers=request_headers,
                    data=data,
                    json=json,
                    timeout=effective_timeout,
                )
            except HttpRequestError as e:
                last_error = e
                # Only retry transient failures: connection/timeout errors and
                # 5xx / 429. 4xx (other than 429) are deterministic client errors
                # and retrying just wastes time.
                if not _is_retryable(e) or attempt_index == attempts - 1:
                    raise
                _logger.warning(
                    "HTTP {method} {url} attempt {attempt}/{attempts} failed ({reason}); retrying",
                    method=method,
                    url=url,
                    attempt=attempt_index + 1,
                    attempts=attempts,
                    reason=str(e),
                )

        # Unreachable in practice (the loop either returns or raises), but keeps
        # the type checker happy and guards against attempts<=0 edge cases.
        if last_error is not None:
            raise last_error
        msg = "HTTP request produced no result"
        raise HttpRequestError(msg, method=method, url=url)

    async def __do_single_request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None,
        headers: Mapping[str, str],
        data: bytes | str | None,
        json: Any,  # noqa: ANN401
        timeout: float,  # noqa: ASYNC109
    ) -> HttpResponse:
        session = self._get_session()
        client_timeout = aiohttp.ClientTimeout(total=timeout)

        try:
            async with session.request(
                method,
                url,
                params=params,
                headers=headers,
                data=data,
                json=json,
                timeout=client_timeout,
            ) as raw:
                body = await raw.read()
                response = HttpResponse(
                    status=raw.status,
                    headers=raw.headers,
                    body=body,
                    method=method,
                    url=url,
                )
        except TimeoutError as e:
            timeout_message = f"request timed out after {timeout:g}s"
            raise HttpRequestError(
                timeout_message,
                method=method,
                url=url,
            ) from e
        except aiohttp.ClientError as e:
            connection_message = f"connection error: {e}"
            raise HttpRequestError(
                connection_message,
                method=method,
                url=url,
            ) from e

        if not response.is_success():
            raise HttpRequestError(
                "non-success status",
                method=method,
                url=url,
                status=response.status,
                body_snippet=make_body_snippet(response.text(errors_ok=True)),
            )

        return response


def _is_retryable(error: HttpRequestError) -> bool:
    # No status => connection error or timeout => retry.
    if error.status is None:
        return True
    # Retry on 429 (rate limited) and any 5xx (server-side transient).
    too_many_requests = 429
    server_error_floor = 500
    return error.status == too_many_requests or error.status >= server_error_floor
