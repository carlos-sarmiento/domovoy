"""Optional authenticated app dashboard on the Domovoy web server."""

from __future__ import annotations

import json
import logging
import secrets
from base64 import b64decode
from collections import deque
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web

from domovoy.applications.dashboard import DashboardHistorySample
from domovoy.core.app_infra import AppStatus
from domovoy.plugins.hass.exceptions import HassError

from .dashboard_settings import discover_settings, validate_value

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from domovoy.core.app_infra import AppWrapper
    from domovoy.plugins.hass.core import EntityState

    from .dashboard_settings import SettingValue

ASSETS = Path(__file__).with_name("dashboard_assets")


class AppLogBuffer(logging.Handler):
    def __init__(self, wrapper: AppWrapper) -> None:
        super().__init__(logging.INFO)
        self.app_id = str(id(wrapper))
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


class WebDashboard:
    def __init__(
        self,
        token: str | None,
        get_apps: Callable[[], Awaitable[dict[str, AppWrapper]]],
        save_settings: Callable[[AppWrapper, dict[str, SettingValue]], Awaitable[None]],
    ) -> None:
        self._token = token.encode() if token is not None else None
        self._csrf = secrets.token_urlsafe()
        self._get_apps = get_apps
        self._save_settings = save_settings
        self._logs: dict[int, tuple[logging.Logger, AppLogBuffer]] = {}

    def watch(self, wrapper: AppWrapper) -> None:
        spec = wrapper.app.dashboard
        if spec is None or not spec.show_logs:
            return
        logger = wrapper.logger
        while isinstance(logger, logging.LoggerAdapter):
            logger = logger.logger
        handler = AppLogBuffer(wrapper)
        logger.addHandler(handler)
        self._logs[id(wrapper)] = (logger, handler)

    def forget(self, wrapper: AppWrapper) -> None:
        log = self._logs.pop(id(wrapper), None)
        if log:
            logger, handler = log
            logger.removeHandler(handler)
            handler.close()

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
            web.get("/dashboard", self.redirect),
            web.get("/dashboard/", self.index),
            web.static("/dashboard/assets", ASSETS),
            web.get("/dashboard/api/apps", self.apps),
            web.get("/dashboard/api/apps/{app}", self.app),
            web.put("/dashboard/api/apps/{app}", self.save),
            web.get("/dashboard/api/apps/{app}/history", self.history),
        ]

    async def redirect(self, _request: web.Request) -> web.StreamResponse:
        raise web.HTTPFound("/dashboard/")

    async def index(self, _request: web.Request) -> web.FileResponse:
        return web.FileResponse(ASSETS / "index.html")

    async def apps(self, _request: web.Request) -> web.Response:
        return web.json_response(
            [
                {"name": name, "title": wrapper.app.dashboard.title, "status": wrapper.status}
                for name, wrapper in (await self._get_apps()).items()
                if wrapper.app.dashboard is not None
            ],
        )

    async def _lookup(self, request: web.Request) -> AppWrapper:
        wrapper = (await self._get_apps()).get(request.match_info["app"])
        if wrapper is None or wrapper.app.dashboard is None:
            raise web.HTTPNotFound
        return wrapper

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
        wrapper: AppWrapper,
    ) -> tuple[list[dict[str, object]], dict[str, str | None], dict[str, str | None], set[str]]:
        fields = []
        artifacts = {item.entity_id: item.label for item in wrapper.app.get_dashboard_artifacts()}
        observed = dict(artifacts)
        domains = set()
        for field in discover_settings(wrapper.config):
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
        wrapper = await self._lookup(request)
        entity_id = request.query.get("entity", "")
        hours = request.query.get("hours", "24")
        if hours not in {"6", "24", "168"}:
            raise web.HTTPBadRequest(text="Invalid history range.")
        _, _, observed, _ = self._dashboard_entities(wrapper)
        if entity_id not in observed:
            raise web.HTTPNotFound(text="Entity is not exposed by this app.")

        transform = wrapper.app.get_dashboard_history(entity_id)
        end = datetime.now(UTC)
        start = end - timedelta(hours=int(hours))
        try:
            result = await wrapper.app.hass.send_raw_command(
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
                        samples.append(DashboardHistorySample(
                            timestamp=timestamp,
                            state=value,
                            attributes=attributes if isinstance(attributes, dict) else {},
                        ))
        response: dict[str, object] = {"start": start.timestamp(), "end": end.timestamp()}
        if transform is None:
            response["points"] = [[sample.timestamp, sample.state] for sample in samples]
        else:
            response["chart"] = asdict(transform(samples))
        return web.json_response(response)

    async def app(self, request: web.Request) -> web.Response:
        wrapper = await self._lookup(request)
        spec = wrapper.app.dashboard
        if spec is None:
            raise web.HTTPNotFound
        fields, artifacts, observed, domains = self._dashboard_entities(wrapper)
        states = {str(state.entity_id): state for state in wrapper.app.hass.get_all_entities()}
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
        log = self._logs.get(id(wrapper))
        return web.json_response(
            {
                "title": spec.title,
                "status": wrapper.status,
                "fields": fields,
                "choices": [
                    self._entity(state) for state in states.values() if state.entity_id.get_domain() in domains
                ],
                "artifacts": sorted(artifacts),
                "updates": updates,
                "revision": self.revision(wrapper),
                "logs": log[1].snapshot() if log else None,
                "csrf": self._csrf,
            },
        )

    @staticmethod
    def revision(wrapper: AppWrapper) -> str:
        fields = [(field.name, field.value) for field in discover_settings(wrapper.config)]
        return sha256(json.dumps([id(wrapper), fields], sort_keys=True).encode()).hexdigest()

    async def save(self, request: web.Request) -> web.Response:
        if not secrets.compare_digest(request.headers.get("X-Domovoy-CSRF", "").encode(), self._csrf.encode()):
            raise web.HTTPForbidden
        wrapper = await self._lookup(request)
        spec = wrapper.app.dashboard
        if spec is None or wrapper.status != AppStatus.RUNNING or not is_dataclass(wrapper.config):
            raise web.HTTPConflict(text="App configuration is unavailable.")
        try:
            payload = await request.json()
        except ValueError as error:
            raise web.HTTPBadRequest(text="Expected a JSON object.") from error
        if not isinstance(payload, dict) or not payload:
            raise web.HTTPBadRequest(text="Choose a setting to change.")
        if request.headers.get("If-Match") != self.revision(wrapper):
            raise web.HTTPConflict(text="Settings changed. Refresh before saving again.")
        fields = {field.name: field for field in discover_settings(wrapper.config) if field.editable}
        entities = {str(state.entity_id) for state in wrapper.app.hass.get_all_entities()}
        changes: dict[str, SettingValue] = {}
        for key, value in payload.items():
            field = fields.get(key)
            if field is None:
                raise web.HTTPBadRequest(text="This setting is not editable.")
            try:
                previous = validate_value(field, field.value)
                allowed = entities.copy()
                if field.kind == "entity" and isinstance(previous, str):
                    allowed.add(previous)
                elif field.kind == "entities" and isinstance(previous, list):
                    allowed.update(entity for entity in previous if isinstance(entity, str))
                changes[key] = validate_value(field, value, allowed)
            except ValueError as error:
                raise web.HTTPBadRequest(text=str(error)) from error
        try:
            await self._save_settings(wrapper, changes)
        except ValueError as error:
            raise web.HTTPConflict(text=str(error)) from error
        return web.json_response({"saved": True})
