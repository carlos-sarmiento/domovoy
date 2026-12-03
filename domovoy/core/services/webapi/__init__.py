import asyncio
from typing import TYPE_CHECKING

from aiohttp import web
from strawberry.aiohttp.views import GraphQLView

from domovoy.core.logging import get_logger
from domovoy.core.services.service import DomovoyService, DomovoyServiceResources

from .schema import build_schema

if TYPE_CHECKING:
    from .dashboard import WebDashboard

_logcore = get_logger(__name__)


class DomovoyWebApi(DomovoyService):
    __resources: DomovoyServiceResources

    def __init__(
        self,
        resources: DomovoyServiceResources,
        *,
        dashboard: WebDashboard | None = None,
    ) -> None:
        super().__init__(resources)
        self.__resources = resources
        self.__dashboard = dashboard

    def start(self) -> None:
        _logcore.info("Configuring webapi")
        schema = build_schema(self.__resources.get_all_apps_by_name)

        middlewares = [self.__dashboard.authenticate] if self.__dashboard else []
        app = web.Application(middlewares=middlewares)
        app.add_routes([web.route("*", "/graphql", GraphQLView(schema=schema))])
        if self.__dashboard:
            app.add_routes(self.__dashboard.routes())

        # set up the web server
        self.__runner = web.AppRunner(app)

        async def app_run() -> None:
            address = self.__resources.config["address"]
            port = self.__resources.config["port"]

            _logcore.info(
                "Starting webapi on address: {address}:{port}",
                address=address,
                port=port,
            )
            await self.__runner.setup()
            await web.TCPSite(
                self.__runner,
                address,
                port,
            ).start()

        asyncio.get_event_loop().create_task(app_run(), name="webapi")

    async def stop(self) -> None:
        _logcore.info("Stopping webapi")

        await self.__runner.cleanup()
