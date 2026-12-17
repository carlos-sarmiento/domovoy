from __future__ import annotations

from dataclasses import dataclass, field

from domovoy.core.services.http.exceptions import HttpRequestError, make_body_snippet
from domovoy.core.services.http.response import HttpResponse
from domovoy.core.services.notify.providers import Priority


@dataclass(frozen=True)
class HttpRequestRecord:
    method: str
    url: str
    kwargs: dict[str, object] = field(default_factory=dict)


class RecordingHttpCore:
    """Small outbound HTTP stub used by ``HttpPlugin`` in harness tests."""

    def __init__(self) -> None:
        self.requests: list[HttpRequestRecord] = []
        self.responses: dict[tuple[str, str], HttpResponse] = {}
        self.default_response = HttpResponse(status=200, headers={}, body=b"{}", method="GET", url="")

    def set_response(self, method: str, url: str, response: HttpResponse) -> None:
        self.responses[(method.upper(), url)] = response

    async def request(self, method: str, url: str, **kwargs: object) -> HttpResponse:
        method = method.upper()
        self.requests.append(HttpRequestRecord(method=method, url=url, kwargs=dict(kwargs)))
        configured = self.responses.get((method, url))
        if configured is not None:
            response = configured
        else:
            response = HttpResponse(
                status=self.default_response.status,
                headers=dict(self.default_response.headers),
                body=self.default_response.content,
                method=method,
                url=url,
            )

        # Mirror the real HttpCore contract: any non-2xx status raises
        # HttpRequestError so harness tests actually exercise error-handling
        # branches (poll_into error policies, get_json try/except, etc.).
        if not response.is_success():
            raise HttpRequestError(
                "non-success status",
                method=method,
                url=url,
                status=response.status,
                body_snippet=make_body_snippet(response.text(errors_ok=True)),
            )

        return response

    async def stop(self) -> None:
        return None


@dataclass(frozen=True)
class NotificationRecord:
    message: str
    channel: str | None
    title: str | None
    priority: Priority
    tags: list[str] | None
    click: str | None


class RecordingNotifyCore:
    """Notification core stub that records sends without network access."""

    def __init__(self) -> None:
        self.notifications: list[NotificationRecord] = []

    async def send(
        self,
        message: str,
        *,
        channel: str | None = None,
        title: str | None = None,
        priority: Priority = Priority.DEFAULT,
        tags: list[str] | None = None,
        click: str | None = None,
    ) -> None:
        self.notifications.append(
            NotificationRecord(
                message=message,
                channel=channel,
                title=title,
                priority=priority,
                tags=tags,
                click=click,
            ),
        )
