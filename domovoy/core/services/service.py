from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from domovoy.core.app_infra import AppWrapper

if TYPE_CHECKING:
    from domovoy.core.reload_history import ReloadEvent
    from domovoy.plugins.hass.core import HassCore


class ReloadResult(Protocol):
    success: bool
    message: str
    event: ReloadEvent | None


class WebhookInvoker(Protocol):
    async def __call__(
        self,
        app_name: str,
        path: str,
        raw_body: bytes | str,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        *,
        request_id: str | None = None,
        method: str = "POST",
    ) -> tuple[int, Any]: ...


@dataclass(kw_only=True)
class DomovoyServiceResources:
    start_dependent_apps_callback: Callable[[], Awaitable[None]]
    stop_dependent_apps_callback: Callable[[], Awaitable[None]]
    get_all_apps_by_name: Callable[[], Awaitable[dict[str, AppWrapper]]]
    # Minimal info for apps that failed at initialize() with no live instance
    # (invisible to get_all_apps_by_name). Powers MCP find_failing_apps /
    # get_engine_stats so a failed-at-init app is not silently dropped.
    get_failed_app_infos: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None
    request_shutdown: Callable[[], None] | None = None
    invoke_webhook: WebhookInvoker | None = None
    restart_app: Callable[[str], Awaitable[Any]] | None = None
    get_engine_info: Callable[[], tuple[float, bool | None]] | None = None
    # Recent reload events + reload-on-demand.
    get_reload_history: Callable[[int | None], list[Any]] | None = None
    reload_on_demand: Callable[[str], Awaitable[Any]] | None = None
    # Reload counter for metrics endpoint.
    get_reload_count: Callable[[], int] | None = None
    # Recent watchdog auto-restart records.
    get_watchdog_history: Callable[[int | None], list[Any]] | None = None
    # Callable that returns True when a webhook path has a
    # per-webhook auth policy registered (and should bypass the global
    # bearer gate).  None means "no bypass check available" (always use
    # the global gate).
    webhook_has_own_auth: Callable[[str, str], bool] | None = None
    webhooks_enabled: bool = True
    config: dict[str, Any] = field(default_factory=dict)
    # Home-debugging MCP tools need access to the HA state cache
    # and the configured app directory for source-file containment.
    hass_core: HassCore | None = None
    app_path: str | None = None
    # Fire a custom event onto the HA event bus for the generic,
    # config-gated MCP fire_event tool. None when HA is not configured.
    fire_event: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None


class DomovoyService:
    # Use a single-underscore name so subclasses can access the
    # resources dict without going through name-mangled `_DomovoyService__resources`.
    _resources: DomovoyServiceResources

    def __init__(self, resources: DomovoyServiceResources) -> None:
        self._resources = resources

    async def _stop_related_apps(self) -> None:
        await self._resources.stop_dependent_apps_callback()

    async def start_dependent_apps(self) -> None:
        await self._resources.start_dependent_apps_callback()
