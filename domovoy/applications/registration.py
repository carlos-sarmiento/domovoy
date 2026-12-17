from __future__ import annotations

import inspect
from pathlib import Path
from typing import Literal, TypeVar

from domovoy.applications import AppBase, AppConfigBase
from domovoy.core.collect import CollectedApp, get_active_collector
from domovoy.core.configuration import get_main_config
from domovoy.core.engine.active_engine import get_active_engine
from domovoy.core.logging import get_logger

_logcore = get_logger(__name__)

TConfig = TypeVar("TConfig", bound=AppConfigBase)


def _resolve_app_suffix() -> str:
    """Return the configured app suffix, honoring an active collect-only context.

    During collect-only imports (``domovoy validate``, the testing harness) no
    ``MainConfig`` is installed, so the suffix comes from the active collector.
    """
    collector = get_active_collector()
    if collector is not None:
        return collector.app_suffix
    return get_main_config().app_suffix


def __actual_registration[TConfig: AppConfigBase](
    *,
    app_class: type[AppBase[TConfig]],
    app_name: str,
    module_name: str,
    app_file_path: str,
    config: AppConfigBase | None,
    logging_config_name: str | None,
    ignore: Literal[True, False],
    watchdog: bool = True,
) -> None:
    # Collect-only mode: record the registration instead of
    # touching the engine. No active engine or event loop is required, so the
    # app modules can be imported entirely offline.
    collector = get_active_collector()
    if collector is not None:
        collector.record(
            CollectedApp(
                app_name=app_name,
                app_class=app_class,
                config=config,
                module_name=module_name,
                app_file_path=app_file_path,
                logging_config_name=logging_config_name,
                ignored=bool(ignore),
            ),
        )
        return

    if ignore:
        get_logger(module_name).warning(
            "App Registration for {app_name} in module: {path} is set to be ignored. App wasn't registered",
            app_name=app_name,
            path=app_file_path,
        )
        return

    get_active_engine().schedule_app_registration(
        app_class=app_class,
        app_name=app_name,
        app_path=app_file_path,
        config=config,
        logging_config_name=logging_config_name,
        watchdog=watchdog,
    )


def register_app(
    *,
    app_class: type[AppBase[TConfig]],
    app_name: str,
    config: TConfig | None = None,
    logging_config_name: str | None = None,
    ignore: bool = False,
    watchdog: bool = True,
) -> None:
    """Register an app in the current running instance of the Domovy App Engine.

    Args:
    ----
        app_class (type[AppBase[TConfig]]): The class defining the App to instantiate
        app_name (str): The name/id for the app. Needs to be unique across all apps.
        config (TConfig | None, optional): An instance of the configuration for the App. Will throw if app takes a
          config and one is not provided. Defaults to None.
        logging_config_name (str | None, optional): The name of the logging config to use for this app. If not
          explicitly defined in config, a new config using this name will be created, using the _app_default logging
          config. Defaults to None.
        ignore (bool, optional): Whether this registration should be ignored and not actually ran into the system. Can
          be used to avoid an instance running without removing or commenting the code out. Defaults to False.
        watchdog (bool, optional): Whether the watchdog may auto-restart this app when it enters FAILED.
          Defaults to True. Set to False to opt this app out (the engine-level ``watchdog.enabled`` config still gates
          the feature globally). Ignored in collect-only mode.

    """
    frm = inspect.stack()[1]
    mod = inspect.getmodule(frm[0])

    if mod is None:
        _logcore.error(
            "Error when trying to retrieve the module which called register_app for app {app_name}."
            " App wasn't registered",
            app_name=app_name,
        )
        return

    app_file_path = mod.__file__ or ""
    app_suffix = _resolve_app_suffix()

    if not app_file_path.endswith(f"{app_suffix}.py"):
        collector = get_active_collector()
        if collector is not None:
            # Collect-only: record the mismatch as a finding instead of logging
            # and dropping it, so validate can surface a suffix warning.
            collector.record_suffix_mismatch(
                CollectedApp(
                    app_name=app_name,
                    app_class=app_class,
                    config=config,
                    module_name=mod.__name__,
                    app_file_path=app_file_path,
                    logging_config_name=logging_config_name,
                    ignored=bool(ignore),
                ),
            )
            return
        get_logger(mod.__name__).error(
            "Attempting to register an app from a regular python file {path}."
            " Apps should be registered only in files that end in {suffix}.py",
            path=app_file_path,
            suffix=app_suffix,
        )
        return

    if logging_config_name is None:
        logging_config_name = Path(app_file_path).name.removesuffix(f"{app_suffix}.py")

    __actual_registration(
        app_class=app_class,
        app_name=app_name,
        module_name=mod.__name__,
        app_file_path=app_file_path,
        config=config,
        logging_config_name=logging_config_name,
        ignore=ignore,
        watchdog=watchdog,
    )


def register_app_multiple(
    *,
    app_class: type[AppBase[TConfig]],
    configs: dict[str, TConfig],
    logging_config_name: str | None = None,
    ignore: Literal[True, False] = False,
    watchdog: bool = True,
) -> None:
    """Register a group of apps in the current running instance of the Domovy App Engine, each one using its own config.

    Args:
    ----
        app_class (type[AppBase[TConfig]]): The class defining the App to instantiate
        configs (dict[str, TConfig]): Dictionary in which keys are the names of each app instance. The value of each
          key is an instance of the configuration for the App. Will throw if app takes a config and one is not provided
        logging_config_name (str | None, optional): The name of the logging config to use for this app. If not
          explicitly defined in config, a new config using this name will be created, using the _app_default logging
          config. Defaults to None.
        ignore (bool, optional): Whether this registration should be ignored and not actually ran into the system. Can
          be used to avoid an instance running without removing or commenting the code out. Defaults to False.
        watchdog (bool, optional): Whether the watchdog may auto-restart these apps when they enter FAILED.
          Defaults to True; applies to every instance in ``configs``.

    """
    frm = inspect.stack()[1]
    mod = inspect.getmodule(frm[0])

    if mod is None:
        _logcore.error(
            "Error when trying to retrieve the module which called register_app for apps {app_names}."
            " Apps weren't registered",
            app_names=configs.keys(),
        )
        return

    app_file_path = mod.__file__ or ""
    app_suffix = _resolve_app_suffix()

    if not app_file_path.endswith(f"{app_suffix}.py"):
        collector = get_active_collector()
        if collector is not None:
            for app_name, config in configs.items():
                collector.record_suffix_mismatch(
                    CollectedApp(
                        app_name=app_name,
                        app_class=app_class,
                        config=config,
                        module_name=mod.__name__,
                        app_file_path=app_file_path,
                        logging_config_name=logging_config_name,
                        ignored=bool(ignore),
                    ),
                )
            return
        get_logger(mod.__name__).error(
            "Attempting to register apps from a regular python file {path}."
            " Apps should be registered only in files that end in {suffix}.py",
            path=app_file_path,
            suffix=app_suffix,
        )
        return

    for app_name, config in configs.items():
        __actual_registration(
            app_class=app_class,
            app_name=app_name,
            module_name=mod.__name__,
            app_file_path=app_file_path,
            config=config,
            logging_config_name=logging_config_name,
            ignore=ignore,
            watchdog=watchdog,
        )
