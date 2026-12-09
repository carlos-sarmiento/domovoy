from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, cast

from domovoy.applications import AppBase, AppConfigBase

from .declarations import AppDashboard
from .web import get_dashboard_server

if TYPE_CHECKING:
    from domovoy.plugins.callbacks import CallbacksPlugin
    from domovoy.plugins.hass import HassPlugin
    from domovoy.plugins.logger import LoggerPlugin
    from domovoy.plugins.meta import MetaPlugin
    from domovoy.plugins.servents import ServentsPlugin
    from domovoy.plugins.time import TimePlugin
    from domovoy.plugins.utils import UtilsPlugin

    from .declarations import DashboardArtifact, DashboardHistoryFunction


class DashboardMixin[TConfig: AppConfigBase](AppBase[TConfig]):
    """Serve a web dashboard for an app's settings, entities and logs.

    Inherit from ``DashboardMixin[MyConfig]`` instead of ``AppBase[MyConfig]``. Settings saved from the dashboard
    are applied on top of the registered config each time the app starts, so ``self.config`` already includes them.
    The registered config, without dashboard overrides, is available as ``self.dashboard_defaults``.

    If the app overrides ``finalize()``, it should call ``await super().finalize()``.
    """

    dashboard: ClassVar[AppDashboard] = AppDashboard()
    dashboard_defaults: TConfig

    def __init__(
        self,
        config: TConfig,
        meta: MetaPlugin,
        log: LoggerPlugin,
        scheduler: CallbacksPlugin,
        hass: HassPlugin,
        servents: ServentsPlugin,
        utils: UtilsPlugin,
        time: TimePlugin,
    ) -> None:
        super().__init__(config, meta, log, scheduler, hass, servents, utils, time)
        self.dashboard_defaults = config
        self.__dashboard_registered = False
        server = get_dashboard_server()
        if server is not None:
            self.config = cast("TConfig", server.settings.apply(meta.get_app_name(), config))

    def get_dashboard_artifacts(self) -> tuple[DashboardArtifact, ...]:
        """Return the read-only entities produced or monitored by this app."""
        return ()

    def get_dashboard_history(self, _entity_id: str, /) -> DashboardHistoryFunction | None:
        """Return the history transform for an exposed entity, or None to graph its state."""
        return None

    async def initialize(self) -> None:
        await super().initialize()
        # Domovoy calls the parent class's initialize() before the app's own, so this can run twice.
        if self.__dashboard_registered:
            return
        self.__dashboard_registered = True
        server = get_dashboard_server()
        if server is None:
            return
        # The app logger is shared by every instance of the app. Records carry the wrapper id as app_id.
        wrapper = self.log._wrapper  # noqa: SLF001
        server.register(self, wrapper.logger, str(id(wrapper)))
        try:
            await server.start()
        except OSError as error:
            self.log.exception("Could not start the dashboard server", error)

    async def finalize(self) -> None:
        server = get_dashboard_server()
        if server is not None:
            server.unregister(self)
        await super().finalize()
