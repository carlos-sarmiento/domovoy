"""The web server shared by every app that uses DashboardMixin.

The server runs on its own listener, separate from Domovoy's core web API. It starts with the first app that
registers and keeps running for the life of the process, so restarting an app from a dashboard request never
stops the server that is handling that request.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from base64 import b64decode
from collections import deque
from dataclasses import asdict, dataclass, is_dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web

from domovoy.core.app_infra import AppStatus
from domovoy.plugins.hass.exceptions import HassError

from .declarations import DashboardHistorySample
from .settings import DashboardSettings, discover_settings, validate_value

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from domovoy.plugins.hass.core import EntityState

    from .mixin import DashboardMixin
    from .settings import SettingValue

    type DashboardApp = DashboardMixin.DashboardMixinImpl

ASSETS = Path(__file__).with_name("assets")

_LOG = logging.getLogger(__name__)
_INACTIVE = {AppStatus.FAILED, AppStatus.TERMINATED}


@dataclass(frozen=True, kw_only=True)
class DashboardServerConfig:
    """Settings shared by every dashboard app. Read from the environment by default."""

    address: str = "0.0.0.0"  # noqa: S104 Domovoy is intended to run inside a docker container
    port: int = 8082
    token: str | None = None
    require_auth: bool = True
    settings_file: Path = Path("storage/dashboard.json")
    assets: Path = ASSETS

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] = os.environ) -> DashboardServerConfig:
        defaults = cls()
        return cls(
            address=environ.get("DOMOVOY_DASHBOARD_ADDRESS", defaults.address),
            port=int(environ.get("DOMOVOY_DASHBOARD_PORT", defaults.port)),
            token=environ.get("DOMOVOY_DASHBOARD_TOKEN") or None,
            require_auth=environ.get("DOMOVOY_DASHBOARD_REQUIRE_AUTH", "true").strip().lower()
            not in {"0", "false", "no", "off"},
            settings_file=Path(environ.get("DOMOVOY_DASHBOARD_SETTINGS_FILE", defaults.settings_file)),
            assets=Path(environ.get("DOMOVOY_DASHBOARD_ASSETS", defaults.assets)),
        )


class AppLogBuffer(logging.Handler):
    def __init__(self, app_id: str) -> None:
        super().__init__(logging.INFO)
        self.app_id = app_id
        self.lines: deque[str] = deque(maxlen=120)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "app_id", None) == self.app_id:
            self.lines.append(self.format(record)[:4000])

    def snapshot(self) -> list[str]:
        self.acquire()
        try:
            return list(self.lines)
        finally:
            self.release()


class DashboardServer:
    def __init__(self, config: DashboardServerConfig) -> None:
        self.config = config
        self.settings = DashboardSettings(config.settings_file)
        self._token = config.token.encode() if config.require_auth and config.token is not None else None
        self._csrf = secrets.token_urlsafe()
        self._apps: dict[str, DashboardApp] = {}
        self._logs: dict[int, tuple[logging.Logger, AppLogBuffer]] = {}
        self._save_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._runner: web.AppRunner | None = None

    # Lifecycle

    async def start(self) -> None:
        async with self._start_lock:
            if self._runner is not None:
                return
            runner = web.AppRunner(self.application())
            await runner.setup()
            try:
                await web.TCPSite(runner, self.config.address, self.config.port).start()
            except BaseException:
                await runner.cleanup()
                raise
            self._runner = runner
            _LOG.info("Serving app dashboards on %s:%s", self.config.address, self.config.port)

    async def stop(self) -> None:
        async with self._start_lock:
            if self._runner is not None:
                await self._runner.cleanup()
                self._runner = None

    def application(self) -> web.Application:
        app = web.Application(middlewares=[self.authenticate])
        app.add_routes(self.routes())
        return app

    # App registry

    def register(self, app: DashboardApp) -> None:
        name = app.app_name
        previous = self._apps.get(name)
        if previous is not None and previous is not app:
            # The previous instance did not unregister, for example because its finalize() skipped super().
            self.unregister(previous)
        self._apps[name] = app
        if not app.options.show_logs or id(app) in self._logs:
            return
        logger, app_id = app.get_log_source()
        while isinstance(logger, logging.LoggerAdapter):
            logger = logger.logger
        handler = AppLogBuffer(app_id)
        logger.addHandler(handler)
        self._logs[id(app)] = (logger, handler)

    def unregister(self, app: DashboardApp) -> None:
        name = app.app_name
        if self._apps.get(name) is app:
            del self._apps[name]
        log = self._logs.pop(id(app), None)
        if log:
            logger, handler = log
            logger.removeHandler(handler)
            handler.close()

    def _live_apps(self) -> dict[str, DashboardApp]:
        return {name: app for name, app in self._apps.items() if app.meta.get_status() not in _INACTIVE}

    # HTTP

    @web.middleware
    async def authenticate(
        self,
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        if self._token is None:
            # A hostile hostname can resolve to a private address after DNS rebinding.
            try:
                host = request.url.host
                if host != "localhost":
                    ip_address(host or "")
            except ValueError as error:
                raise web.HTTPForbidden(text="Use an IP address or localhost in passwordless mode.") from error
        else:
            scheme, _, credentials = request.headers.get("Authorization", "").partition(" ")
            try:
                decoded = b64decode(credentials, validate=True) if scheme.lower() == "basic" else b""
            except ValueError:
                decoded = b""
            username, separator, password = decoded.partition(b":")
            if username != b"domovoy" or not separator or not secrets.compare_digest(password, self._token):
                raise web.HTTPUnauthorized(headers={"WWW-Authenticate": 'Basic realm="Domovoy", charset="UTF-8"'})
        response = await handler(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    def routes(self) -> list[web.AbstractRouteDef]:
        return [
            web.get("/", self.redirect),
            web.get("/dashboard", self.redirect),
            web.get("/dashboard/", self.index),
            web.static("/dashboard/assets", self.config.assets),
            web.get("/dashboard/api/apps", self.apps),
            web.get("/dashboard/api/apps/{app}", self.app),
            web.put("/dashboard/api/apps/{app}", self.save),
            web.get("/dashboard/api/apps/{app}/history", self.history),
        ]

    async def redirect(self, _request: web.Request) -> web.StreamResponse:
        raise web.HTTPFound("/dashboard/")

    async def index(self, _request: web.Request) -> web.FileResponse:
        return web.FileResponse(self.config.assets / "index.html")

    async def apps(self, _request: web.Request) -> web.Response:
        return web.json_response(
            [
                {"name": name, "title": app.title, "status": app.meta.get_status()}
                for name, app in self._live_apps().items()
            ],
        )

    def _lookup(self, request: web.Request) -> DashboardApp:
        app = self._live_apps().get(request.match_info["app"])
        if app is None:
            raise web.HTTPNotFound
        return app

    @staticmethod
    def _entity(state: EntityState) -> dict[str, str]:
        return {
            "id": str(state.entity_id),
            "name": str(state.attributes.get("friendly_name") or state.entity_id),
            "state": str(state.state),
            "updated": state.last_updated.isoformat(),
            "unit": str(state.attributes.get("unit_of_measurement") or ""),
        }

    @staticmethod
    def _dashboard_entities(
        app: DashboardApp,
    ) -> tuple[list[dict[str, object]], dict[str, str | None], dict[str, str | None], set[str]]:
        fields = []
        artifacts = {item.entity_id: item.label for item in app.get_artifacts()}
        observed = dict(artifacts)
        domains = set()
        for field in discover_settings(app.config):
            try:
                value = validate_value(field, field.value)
            except ValueError:
                continue
            fields.append(asdict(field) | {"value": value})
            if field.kind == "entity" and isinstance(value, str):
                observed.setdefault(value, None)
            elif field.kind == "entities" and isinstance(value, list):
                for entity_id in value:
                    if isinstance(entity_id, str):
                        observed.setdefault(entity_id, None)
            if field.editable:
                domains.update(field.domains)
        return fields, artifacts, observed, domains

    async def history(self, request: web.Request) -> web.Response:
        app = self._lookup(request)
        entity_id = request.query.get("entity", "")
        hours = request.query.get("hours", "24")
        if hours not in {"6", "24", "168"}:
            raise web.HTTPBadRequest(text="Invalid history range.")
        _, _, observed, _ = self._dashboard_entities(app)
        if entity_id not in observed:
            raise web.HTTPNotFound(text="Entity is not exposed by this app.")

        transform = app.get_history(entity_id)
        end = datetime.now(UTC)
        start = end - timedelta(hours=int(hours))
        try:
            result = await app.hass.send_raw_command(
                "history/history_during_period",
                {
                    "entity_ids": [entity_id],
                    "start_time": start.isoformat(),
                    "end_time": end.isoformat(),
                    "minimal_response": transform is None,
                    "no_attributes": transform is None,
                    "significant_changes_only": transform is None,
                },
            )
        except HassError as error:
            raise web.HTTPBadGateway(text="Home Assistant history is unavailable.") from error
        records = result.get(entity_id) if isinstance(result, dict) else None
        samples = []
        if isinstance(records, list):
            for record in records:
                if isinstance(record, dict):
                    timestamp = record.get("lu", record.get("lc"))
                    value = record.get("s")
                    if isinstance(timestamp, (int, float)) and isinstance(value, str):
                        attributes = record.get("a")
                        samples.append(
                            DashboardHistorySample(
                                timestamp=timestamp,
                                state=value,
                                attributes=attributes if isinstance(attributes, dict) else {},
                            ),
                        )
        response: dict[str, object] = {"start": start.timestamp(), "end": end.timestamp()}
        if transform is None:
            response["points"] = [[sample.timestamp, sample.state] for sample in samples]
        else:
            response["chart"] = asdict(transform(samples))
        return web.json_response(response)

    async def app(self, request: web.Request) -> web.Response:
        app = self._lookup(request)
        fields, artifacts, observed, domains = self._dashboard_entities(app)
        states = {str(state.entity_id): state for state in app.hass.get_all_entities()}
        updates = []
        for entity_id, label in sorted(observed.items()):
            state = states.get(entity_id)
            update = (
                self._entity(state)
                if state
                else {
                    "id": entity_id,
                    "name": entity_id,
                    "state": "Unavailable",
                    "updated": "",
                    "unit": "",
                }
            )
            if label:
                update["name"] = label
            updates.append(update)
        log = self._logs.get(id(app))
        return web.json_response(
            {
                "title": app.title,
                "status": app.meta.get_status(),
                "fields": fields,
                "choices": [
                    self._entity(state) for state in states.values() if state.entity_id.get_domain() in domains
                ],
                "artifacts": sorted(artifacts),
                "updates": updates,
                "revision": self.revision(app),
                "logs": log[1].snapshot() if log else None,
                "csrf": self._csrf,
            },
        )

    @staticmethod
    def revision(app: DashboardApp) -> str:
        fields = [(field.name, field.value) for field in discover_settings(app.config)]
        return sha256(json.dumps([id(app), fields], sort_keys=True).encode()).hexdigest()

    async def save(self, request: web.Request) -> web.Response:
        if not secrets.compare_digest(request.headers.get("X-Domovoy-CSRF", "").encode(), self._csrf.encode()):
            raise web.HTTPForbidden
        app = self._lookup(request)
        if app.meta.get_status() != AppStatus.RUNNING or not is_dataclass(app.config):
            raise web.HTTPConflict(text="App configuration is unavailable.")
        try:
            payload = await request.json()
        except ValueError as error:
            raise web.HTTPBadRequest(text="Expected a JSON object.") from error
        if not isinstance(payload, dict) or not payload:
            raise web.HTTPBadRequest(text="Choose a setting to change.")
        if request.headers.get("If-Match") != self.revision(app):
            raise web.HTTPConflict(text="Settings changed. Refresh before saving again.")
        fields = {field.name: field for field in discover_settings(app.config) if field.editable}
        entities = {str(state.entity_id) for state in app.hass.get_all_entities()}
        changes: dict[str, SettingValue] = {}
        for key, value in payload.items():
            field = fields.get(key)
            if field is None:
                raise web.HTTPBadRequest(text="This setting is not editable.")
            try:
                previous = field.value
                allowed = entities.copy()
                if field.kind == "entity" and isinstance(previous, str):
                    allowed.add(previous)
                elif field.kind == "entities" and isinstance(previous, list):
                    allowed.update(entity for entity in previous if isinstance(entity, str))
                changes[key] = validate_value(field, value, allowed)
            except ValueError as error:
                raise web.HTTPBadRequest(text=str(error)) from error
        try:
            await self.apply_settings(app, changes)
        except ValueError as error:
            raise web.HTTPConflict(text=str(error)) from error
        return web.json_response({"saved": True})

    async def apply_settings(self, app: DashboardApp, changes: dict[str, SettingValue]) -> None:
        """Restart the app with the changes staged, and persist them only if the new instance runs."""
        async with self._save_lock:
            name = app.app_name
            if self._apps.get(name) is not app:
                raise ValueError("The app reloaded. Refresh the dashboard before saving again.")
            if app.meta.get_status() != AppStatus.RUNNING:
                raise ValueError("The app is not running.")
            candidate = self.settings.compatible_overrides(name, app.defaults) | changes
            self.settings.staged[name] = candidate
            try:
                await app.meta.restart_app()
                replacement = self._apps.get(name)
                if replacement is None or replacement is app or replacement.meta.get_status() != AppStatus.RUNNING:
                    raise RuntimeError("App failed to start with staged settings")  # noqa: TRY301
                self.settings.save(name, candidate)
            except Exception as error:
                self.settings.staged.pop(name, None)
                # The restart callback is bound to the app's registration, so it still works from the old instance.
                failed = self._apps.get(name)
                try:
                    await app.meta.restart_app()
                except Exception as restart_error:
                    raise ValueError("Rollback failed. Check the app logs before retrying.") from restart_error
                restored = self._apps.get(name)
                if restored is None or restored is failed or restored.meta.get_status() != AppStatus.RUNNING:
                    raise ValueError("Rollback failed. Check the app logs before retrying.") from error
                raise ValueError("The settings could not be applied. Previous settings were restored.") from error
            finally:
                self.settings.staged.pop(name, None)


_server: DashboardServer | None = None
_server_config_error_logged = False


def get_dashboard_server() -> DashboardServer | None:
    """Return the process-wide dashboard server, or None when its configuration disables it."""
    global _server_config_error_logged
    if _server is not None:
        return _server
    config = DashboardServerConfig.from_environment()
    if config.require_auth and not config.token:
        if not _server_config_error_logged:
            _LOG.warning("App dashboards are disabled because DOMOVOY_DASHBOARD_TOKEN is missing")
            _server_config_error_logged = True
        return None
    return set_dashboard_server(DashboardServer(config))


def set_dashboard_server(server: DashboardServer | None) -> DashboardServer | None:
    """Replace the process-wide dashboard server. Call before any dashboard app starts."""
    global _server
    _server = server
    return server
