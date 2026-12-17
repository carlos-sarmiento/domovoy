from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, TypeVar

from domovoy.core.services.secrets.secret_ref import SecretRef

if TYPE_CHECKING:
    from domovoy.plugins.apps import AppsPlugin
    from domovoy.plugins.callbacks import CallbacksPlugin
    from domovoy.plugins.conditions import ConditionsPlugin
    from domovoy.plugins.hass import HassPlugin
    from domovoy.plugins.http import HttpPlugin
    from domovoy.plugins.llm import LlmPlugin
    from domovoy.plugins.logger import LoggerPlugin
    from domovoy.plugins.meta import MetaPlugin
    from domovoy.plugins.mqtt import MqttPlugin
    from domovoy.plugins.notify import NotifyPlugin
    from domovoy.plugins.servents import ServentsPlugin
    from domovoy.plugins.servents.descriptors import ServentEntityDef
    from domovoy.plugins.storage import StoragePlugin
    from domovoy.plugins.tasks import TasksPlugin
    from domovoy.plugins.time import TimePlugin
    from domovoy.plugins.utils import UtilsPlugin


class AppConfigBase:
    """The base implementation for App configuration classes."""


__all__ = ["AppBase", "AppBaseWithoutConfig", "AppConfigBase", "EmptyAppConfig", "SecretRef"]


class EmptyAppConfig(AppConfigBase):
    """A configuration class with no fields. Used when an app doesn't need config."""


TConfig = TypeVar("TConfig", bound=AppConfigBase)  # , contravariant=True)


class AppBaseWithoutConfig:
    meta: MetaPlugin
    hass: HassPlugin
    callbacks: CallbacksPlugin
    conditions: ConditionsPlugin
    apps: AppsPlugin
    servents: ServentsPlugin
    http: HttpPlugin
    notify: NotifyPlugin
    llm: LlmPlugin
    mqtt: MqttPlugin
    storage: StoragePlugin
    log: LoggerPlugin
    utils: UtilsPlugin
    time: TimePlugin
    tasks: TasksPlugin

    #: Declarative servent entity descriptors collected from the
    #: class body (and inherited from bases). Mapping of attribute name ->
    #: descriptor. Populated by ``__init_subclass__`` so subclasses inherit
    #: their parents' declarations and a redeclared attribute name overrides the
    #: inherited one. See ``domovoy.plugins.servents.descriptors``.
    __servent_defs__: ClassVar[dict[str, ServentEntityDef]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:  # noqa: ANN401 - passthrough to super()
        # Collect declarative servent entity descriptors from the
        # full MRO so subclasses inherit and can override parent declarations.
        super().__init_subclass__(**kwargs)
        # Imported lazily to avoid a package import cycle: the servents package
        # imports from `domovoy.applications` during framework bootstrap, so
        # while `AppBase` itself (which declares no descriptors) is being
        # defined the servents package is only partially initialized. Swallowing
        # ImportError there is safe — the framework base classes never carry
        # declarations; user subclasses are defined long after bootstrap.
        try:
            from domovoy.plugins.servents.descriptors import collect_servent_defs  # noqa: PLC0415
        except ImportError:
            cls.__servent_defs__ = {}
            return

        cls.__servent_defs__ = collect_servent_defs(cls)

    def __init__(
        self,
        meta: MetaPlugin,
        log: LoggerPlugin,
        scheduler: CallbacksPlugin,
        hass: HassPlugin,
        conditions: ConditionsPlugin,
        apps: AppsPlugin,
        servents: ServentsPlugin,
        http: HttpPlugin,
        notify: NotifyPlugin,
        llm: LlmPlugin,
        mqtt: MqttPlugin,
        storage: StoragePlugin,
        utils: UtilsPlugin,
        time: TimePlugin,
        tasks: TasksPlugin,
    ) -> None:
        self.hass = hass
        self.callbacks = scheduler
        self.conditions = conditions
        self.apps = apps
        self.servents = servents
        self.http = http
        self.notify = notify
        self.llm = llm
        self.mqtt = mqtt
        self.storage = storage
        self.meta = meta
        self.log = log
        self.utils = utils
        self.time = time
        self.tasks = tasks

    async def initialize(self) -> None:
        """Initialize the App when it is started.

        The initialize function is called when an app is first started. It can be used to
        setup listeners and other parameters needed during operations.
        """

    async def finalize(self) -> None:
        """Clean up resources when the app is being terminated.

        This function is called when the app is being terminated. It can be used to cleanup
        any resources created or used by the app which are not handled by Domovoy
        """


class AppBase[TConfig: AppConfigBase](AppBaseWithoutConfig):
    config: TConfig

    def __init__(
        self,
        config: TConfig,
        meta: MetaPlugin,
        log: LoggerPlugin,
        scheduler: CallbacksPlugin,
        hass: HassPlugin,
        conditions: ConditionsPlugin,
        apps: AppsPlugin,
        servents: ServentsPlugin,
        http: HttpPlugin,
        notify: NotifyPlugin,
        llm: LlmPlugin,
        mqtt: MqttPlugin,
        storage: StoragePlugin,
        utils: UtilsPlugin,
        time: TimePlugin,
        tasks: TasksPlugin,
    ) -> None:
        super().__init__(
            meta,
            log,
            scheduler,
            hass,
            conditions,
            apps,
            servents,
            http,
            notify,
            llm,
            mqtt,
            storage,
            utils,
            time,
            tasks,
        )
        self.config = config

    async def initialize(self) -> None:
        await super().initialize()

    async def finalize(self) -> None:
        await super().finalize()
