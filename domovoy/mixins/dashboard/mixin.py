from __future__ import annotations

import logging
from typing import TYPE_CHECKING, ClassVar

from domovoy.applications import AppBaseWithoutConfig, AppConfigBase

from .declarations import AppDashboard
from .web import get_dashboard_server

if TYPE_CHECKING:
    from collections.abc import Callable

    from domovoy.plugins.hass import HassPlugin
    from domovoy.plugins.logger import LoggerPlugin
    from domovoy.plugins.meta import MetaPlugin

    from .declarations import DashboardArtifact, DashboardHistoryFunction


class DashboardMixin(AppBaseWithoutConfig):
    """Serve a web dashboard for an app's settings, entities and logs.

    Compose it like any other mixin: ``class MyApp(DashboardMixin, AppBase[MyConfig])``. Settings saved from the
    dashboard are applied to ``self.config`` when the app initializes. The registered config, without them, is
    available as ``self.dashboard.defaults``.
    """

    class DashboardMixinImpl:
        """One app instance's dashboard state. The dashboard server reads the app through this object."""

        def __init__(
            self,
            *,
            meta: MetaPlugin,
            hass: HassPlugin,
            logger: LoggerPlugin,
            options: AppDashboard,
            defaults: AppConfigBase,
            config: AppConfigBase,
            artifacts: Callable[[], tuple[DashboardArtifact, ...]],
            history: Callable[[str], DashboardHistoryFunction | None],
        ) -> None:
            self.meta = meta
            self.hass = hass
            self.options = options
            self.defaults = defaults
            self.config = config
            self.__log = logger
            self.__artifacts = artifacts
            self.__history = history

        @property
        def app_name(self) -> str:
            return self.meta.get_app_name()

        @property
        def title(self) -> str:
            return self.options.title or self.app_name

        def get_artifacts(self) -> tuple[DashboardArtifact, ...]:
            return self.__artifacts()

        def get_history(self, entity_id: str) -> DashboardHistoryFunction | None:
            return self.__history(entity_id)

        def get_log_source(self) -> tuple[logging.Logger | logging.LoggerAdapter, str]:
            """Return the app's logger and the app_id its records carry, which tells instances apart."""
            wrapper = self.__log._wrapper  # noqa: SLF001
            return wrapper.logger, str(id(wrapper))

    dashboard_options: ClassVar[AppDashboard] = AppDashboard()
    dashboard: DashboardMixinImpl

    async def initialize(self) -> None:
        # Domovoy calls the parent's initialize() and then the app's own, so this can run twice per instance.
        first_call = getattr(self, "dashboard", None) is None
        if first_call:
            # Apply saved settings before the rest of the chain runs, so every mixin and the app see them.
            # AppBaseWithoutConfig declares no config, and declaring one here would clash with AppBase[TConfig].
            defaults: AppConfigBase = getattr(self, "config")  # noqa: B009
            server = get_dashboard_server()
            config = server.settings.apply(self.meta.get_app_name(), defaults) if server else defaults
            setattr(self, "config", config)  # noqa: B010
            self.dashboard = DashboardMixin.DashboardMixinImpl(
                meta=self.meta,
                hass=self.hass,
                logger=self.log,
                options=self.dashboard_options,
                defaults=defaults,
                config=config,
                artifacts=self.get_dashboard_artifacts,
                history=self.get_dashboard_history,
            )

        await super().initialize()

        if first_call and (server := get_dashboard_server()) is not None:
            server.register(self.dashboard)
            try:
                await server.start()
            except OSError as error:
                self.log.exception("Could not start the dashboard server", error)

    async def finalize(self) -> None:
        server = get_dashboard_server()
        dashboard = getattr(self, "dashboard", None)
        if server is not None and dashboard is not None:
            server.unregister(dashboard)
        await super().finalize()

    def get_dashboard_artifacts(self) -> tuple[DashboardArtifact, ...]:
        """Return the read-only entities produced or monitored by this app. Override to expose some."""
        return ()

    def get_dashboard_history(self, _entity_id: str, /) -> DashboardHistoryFunction | None:
        """Return the history transform for an exposed entity, or None to graph its state. Override to customize."""
        return None
