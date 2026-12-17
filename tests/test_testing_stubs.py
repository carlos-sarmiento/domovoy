"""Tests for the harness HTTP stub.

``RecordingHttpCore`` must mirror the real ``HttpCore`` contract and raise
``HttpRequestError`` on non-2xx responses, so harness tests actually exercise
error-handling branches instead of silently receiving a fake success.
"""

from __future__ import annotations

import pytest

from domovoy.core.services.http.exceptions import HttpRequestError
from domovoy.core.services.http.response import HttpResponse
from domovoy.testing.stubs import RecordingHttpCore


async def test_records_and_returns_success() -> None:
    core = RecordingHttpCore()
    core.set_response("GET", "http://x/ok", HttpResponse(status=200, headers={}, body=b"{}", method="GET", url="http://x/ok"))
    resp = await core.request("GET", "http://x/ok")
    assert resp.status == 200
    assert core.requests[-1].url == "http://x/ok"


async def test_raises_on_non_2xx() -> None:
    core = RecordingHttpCore()
    core.set_response(
        "GET",
        "http://x/boom",
        HttpResponse(status=500, headers={}, body=b'{"error":"nope"}', method="GET", url="http://x/boom"),
    )
    with pytest.raises(HttpRequestError) as exc:
        await core.request("GET", "http://x/boom")
    assert exc.value.status == 500
    # The request is still recorded even though it raised.
    assert core.requests[-1].url == "http://x/boom"


async def test_raises_on_404() -> None:
    core = RecordingHttpCore()
    core.set_response(
        "POST",
        "http://x/missing",
        HttpResponse(status=404, headers={}, body=b"", method="POST", url="http://x/missing"),
    )
    with pytest.raises(HttpRequestError):
        await core.request("POST", "http://x/missing")
