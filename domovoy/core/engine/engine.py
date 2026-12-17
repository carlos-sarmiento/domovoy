from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from logging import DEBUG, WARNING
from typing import Any, ParamSpec

from domovoy.applications import (
    AppBase,
    AppConfigBase,
)
from domovoy.core.app_infra import (
    AppActionResult,
    AppStatus,
    AppWrapper,
    EmptyAppConfig,
)
from domovoy.core.configuration import HealthDeviceConfig as HealthDeviceConfigAlias
from domovoy.core.configuration import get_main_config
from domovoy.core.context import context_logger
from domovoy.core.failure_notifications import AppFailureNotifier, build_notifier_from_config
from domovoy.core.logging import get_logger
from domovoy.core.loop_monitor import EventLoopBlockMonitor, LoopStall
from domovoy.core.registration_summary import build_app_registration_summary
from domovoy.core.reload_history import ReloadEvent, ReloadHistory
from domovoy.core.services.callback_register import CallbackRegister
from domovoy.core.services.event_listener import EventListener
from domovoy.core.services.history import (
    HistoryPersistence,
    clear_history_persistence,
    get_history_persistence,
    set_history_persistence,
)
from domovoy.core.services.http import HttpCore
from domovoy.core.services.llm import LlmCore
from domovoy.core.services.mqtt import MqttCore
from domovoy.core.services.notify import NotifyCore
from domovoy.core.services.secrets.vault import SecretsVault, bind_secret_refs
from domovoy.core.services.secrets.watcher import SecretsFileWatcher
from domovoy.core.services.service import DomovoyServiceResources, ReloadResult
from domovoy.core.services.shell import ShellServer
from domovoy.core.services.storage import StorageCore
from domovoy.core.services.webapi import DomovoyWebApi
from domovoy.core.task_utils import run_and_forget_task
from domovoy.core.watchdog import WatchdogRestartRecord, WatchdogState, WatchdogSupervisor
from domovoy.plugins.apps import AppsPlugin
from domovoy.plugins.callbacks import (
    CallbacksPlugin,
)
from domovoy.plugins.conditions import ConditionsPlugin
from domovoy.plugins.hass import HassPlugin
from domovoy.plugins.hass.core import HassCore
from domovoy.plugins.http import HttpPlugin
from domovoy.plugins.llm import LlmPlugin
from domovoy.plugins.logger import LoggerPlugin
from domovoy.plugins.meta import MetaPlugin
from domovoy.plugins.mqtt import MqttPlugin
from domovoy.plugins.notify import NotifyPlugin
from domovoy.plugins.servents import ServentsPlugin
from domovoy.plugins.storage import StoragePlugin
from domovoy.plugins.tasks import TasksPlugin
from domovoy.plugins.time import TimePlugin
from domovoy.plugins.utils import UtilsPlugin

_logcore = get_logger(__name__)

P = ParamSpec("P")


@dataclass
class AppRegistration:
    app_class: type[AppBase[Any]]
    app_name: str
    app_path: str
    config: AppConfigBase
    logging_config_name: str
    active_instance: AppWrapper | None
    # per-app watchdog opt-out. True (default) means the watchdog
    # may auto-restart this app when it enters FAILED (subject to the global
    # watchdog.enabled config); False opts it out entirely.
    watchdog: bool = True
    # An app that raises in initialize() is terminated, which
    # clears active_instance — so without this marker get_stats() would count it
    # as TERMINATED and the FAILED status (health device, startup summary) would
    # be lost. Set True when a start attempt fails, cleared when a start attempt
    # begins (so a subsequent successful start clears it).
    failed: bool = False

    def get_app_name_for_logs(self) -> str:
        return f"{self.app_class.__name__}.{self.app_name}"

    def __hash__(self) -> int:
        return self.app_name.__hash__()


@dataclass
class AppEngineStats:
    total_apps: int
    apps_per_status: dict[AppStatus, list[str]]


class AppEngine:
    __apps_by_path: dict[str, set[AppRegistration]]
    __app_registrations: dict[str, AppRegistration]

    __event_listener: EventListener
    __hass_core: HassCore | None
    __http_core: HttpCore
    __notify_core: NotifyCore
    __llm_core: LlmCore | None
    __mqtt_core: MqttCore | None
    __storage_core: StorageCore
    __webapi: DomovoyWebApi | None
    __startup_time: float
    __reload_history: ReloadHistory
    __reload_counter: int
    __reload_on_demand_callable: Callable[[str], Awaitable[ReloadResult]] | None
    # HA failure notification sink, constructed from config in __init__.
    __failure_notifier: AppFailureNotifier
    # reference to the running health-app instance for push updates.
    # None when health_device is disabled or HA is not configured.
    __health_app: Any | None
    # background task for daily error digest scheduling.
    # None unless error_digest.enabled is true.
    _error_digest_task: Any | None
    # auto-restart supervisor for FAILED apps. Always constructed
    # (it is a cheap no-op when watchdog.enabled is false).
    __watchdog: WatchdogSupervisor
    # attachable async console. None unless shell.enabled is true.
    __shell_server: ShellServer | None
    # event-loop stall detector. None unless loop_monitor.enabled.
    __loop_monitor: EventLoopBlockMonitor | None
    # registrations started by register_app() during a module
    # (re)import that have not finished starting their app yet.
    __pending_registrations: set[asyncio.Task[Any]]

    def __init__(self, *, request_shutdown: Callable[[], None] | None = None) -> None:
        self.__apps_by_path = {}
        self.__app_registrations = {}
        self.__pending_registrations = set()
        # Per-app-name lock serializing all lifecycle transitions (start,
        # terminate, reload) for a given app. Keyed by app_name so that a
        # replaced registration still shares the same lock as its predecessor,
        # preventing interleaved initialize()/finalize() and zombie apps.
        self.__app_locks: dict[str, asyncio.Lock] = {}
        self.__request_shutdown = request_shutdown
        self.__startup_time = time.time()
        self.__health_app = None
        self._error_digest_task = None

        config = get_main_config()
        # bounded ring of recent hot-reload events plus
        # a monotonic id so each reload cascade gets a stable "Reload #N" label.
        self.__reload_history = ReloadHistory(maxlen=config.reload_history.history_size)
        self.__reload_counter = 0
        # build the failure notifier from the notifications config.
        self.__failure_notifier = build_notifier_from_config(config.notifications)
        # started in start(), which runs on the event loop.
        self.__loop_monitor = None
        if config.loop_monitor.enabled:
            self.__loop_monitor = EventLoopBlockMonitor(
                threshold_seconds=config.loop_monitor.threshold_seconds,
                on_block=self.__on_event_loop_blocked,
            )
        # build the watchdog supervisor. Cheap no-op when disabled.
        self.__watchdog = WatchdogSupervisor(
            enabled=config.watchdog.enabled,
            max_retries=config.watchdog.max_retries,
            backoff_schedule=tuple(config.watchdog.backoff_schedule),
            stability_window_seconds=config.watchdog.stability_window_seconds,
            history_size=config.watchdog.history_size,
            restart_app=self.restart_app,
            is_app_running=self.__is_app_running,
            notify_exhausted=self.__notify_watchdog_exhausted,
            opted_out=self.__app_opted_out_of_watchdog,
        )
        self.__reload_on_demand_callable = None
        webapi_config = config.webapi

        # Secrets Vault. Load and bind before constructing services so web API
        # token SecretRefs are live for the first request and can rotate on reload.
        self.__secrets_vault: SecretsVault | None = None
        self.__secrets_watcher: SecretsFileWatcher | None = None
        if config.secrets is not None:
            fernet_key = os.environ.get("DOMOVOY_VAULT_KEY")
            password_file = os.environ.get("DOMOVOY_VAULT_PASSWORD_FILE") or config.secrets.vault_password_file
            self.__secrets_vault = SecretsVault(
                config.secrets.file,
                fernet_key=fernet_key,
                password_file=password_file,
            )
            self.__secrets_vault.load()
            self.__secrets_watcher = SecretsFileWatcher(config.secrets.file, self.__secrets_vault)
        else:
            _logcore.warning(
                "Secrets are not configured; SecretRef values will be unavailable. "
                "Set 'secrets.file' in config.yml to enable secrets.",
            )

        bind_secret_refs(config.webapi, self.__secrets_vault)

        self.__event_listener = EventListener(
            DomovoyServiceResources(
                start_dependent_apps_callback=self.__build_start_apps_using_service_callback(),
                stop_dependent_apps_callback=self.__build_terminate_apps_using_service_callback(),
                get_all_apps_by_name=self.__get_all_apps_by_name,
                config={},
            ),
        )
        # Engine-owned shared aiohttp.ClientSession for the outbound HTTP plugin
        #. Created lazily on first use, closed once on engine stop.
        self.__http_core = HttpCore()
        # Engine-owned notification coordinator. Built from config
        # once; shares the HttpCore session so no extra connections are opened.
        # Channel SecretRefs ({secret: key} in config.yml) are bound to the
        # vault and resolved lazily at send time, so vault hot-reload rotates
        # provider credentials without a restart.
        self.__notify_core = NotifyCore(config.notify, self.__http_core)
        bind_secret_refs(self.__notify_core, self.__secrets_vault)
        # Engine-owned LLM coordinator. Optional — None when no
        # 'llm:' block is present in config.yml.  api_key SecretRef is bound and
        # resolved lazily at call time so vault hot-reload rotates keys.
        if config.llm is not None:
            self.__llm_core = LlmCore(config.llm, self.__http_core)
            bind_secret_refs(self.__llm_core, self.__secrets_vault)
        else:
            self.__llm_core = None
        # Engine-owned MQTT broker connection. Optional — None when
        # no 'mqtt:' block is present in config.yml; self.mqtt then raises
        # DomovoyMqttNotEnabledError. Username/password SecretRefs are bound and
        # resolved on every (re)connect so vault hot-reload rotates credentials.
        if config.mqtt is not None:
            self.__mqtt_core = MqttCore(config.mqtt)
            bind_secret_refs(self.__mqtt_core, self.__secrets_vault)
        else:
            self.__mqtt_core = None
        # Engine-owned SQLite database backing self.storage. One file per deployment; per-app namespacing keeps apps
        # isolated. Opened lazily on first use, closed once on engine stop.
        self.__storage_core = StorageCore(config.storage.database_path)
        # optional durable run/log history, layered on the same
        # StorageCore DB (no second file). Opt-in — None unless enabled. Wired as
        # a module singleton so the callback hot path, reload/watchdog record
        # sites, and the ring-buffer log emit path reach it without threading a
        # reference through every constructor. start()/stop() manage the
        # write-behind flush loop.
        if config.history_persistence.enabled:
            from domovoy.core.logging import get_ring_buffer_handler  # noqa: PLC0415

            self.__history_persistence: HistoryPersistence | None = HistoryPersistence(
                self.__storage_core,
                config.history_persistence,
            )
            set_history_persistence(self.__history_persistence)
            # Feed WARNING+ ring-buffer emits into the write-behind queue.
            get_ring_buffer_handler().set_history_sink(self.__history_persistence.record_log_entry)
        else:
            self.__history_persistence = None
            clear_history_persistence()
        self.__callback_register = CallbackRegister(
            DomovoyServiceResources(
                start_dependent_apps_callback=self.__build_start_apps_using_service_callback(),
                stop_dependent_apps_callback=self.__build_terminate_apps_using_service_callback(),
                get_all_apps_by_name=self.__get_all_apps_by_name,
                webhooks_enabled=webapi_config.webhooks.enabled,
                config={},
            ),
            self.__event_listener,
            self.__mqtt_core,
        )
        if config.hass_enabled:
            self.__hass_core = HassCore(
                DomovoyServiceResources(
                    start_dependent_apps_callback=self.__build_start_apps_using_service_callback(),
                    stop_dependent_apps_callback=self.__build_terminate_apps_using_service_callback(),
                    get_all_apps_by_name=self.__get_all_apps_by_name,
                    config={
                        "hass_url": config.hass_url,
                        "hass_access_token": config.hass_access_token,
                    },
                ),
                self.__event_listener,
            )
        else:
            self.__hass_core = None
            _logcore.warning("")
            _logcore.warning("=" * 80)
            _logcore.warning("  HOME ASSISTANT IS NOT CONFIGURED")
            _logcore.warning("  Set 'hass_url' and 'hass_access_token' in config.yml to enable HA.")
            _logcore.warning("  Domovoy will run without Home Assistant integration.")
            _logcore.warning("  Any calls to hass.* methods will raise DomovoyHassNotEnabledError.")
            _logcore.warning("=" * 80)
            _logcore.warning("")

        if webapi_config.server_enabled:
            self.__webapi = DomovoyWebApi(
                DomovoyServiceResources(
                    start_dependent_apps_callback=self.__build_start_apps_using_service_callback(),
                    stop_dependent_apps_callback=self.__build_terminate_apps_using_service_callback(),
                    get_all_apps_by_name=self.__get_all_apps_by_name,
                    get_failed_app_infos=self.__get_failed_app_infos,
                    request_shutdown=self.__request_shutdown,
                    invoke_webhook=self.__callback_register.invoke_webhook if webapi_config.webhooks.enabled else None,
                    webhook_has_own_auth=(  # bypass global gate for per-webhook auth paths
                        self.__callback_register.webhook_has_own_auth if webapi_config.webhooks.enabled else None
                    ),
                    restart_app=self.restart_app,
                    get_engine_info=self.__get_engine_info,
                    get_reload_history=self.get_reload_history,
                    reload_on_demand=self.reload_on_demand,
                    get_reload_count=self.get_reload_count,
                    get_watchdog_history=self.get_watchdog_history,
                    config={},
                    # home-debugging tools need access to the HA state
                    # cache and the app directory for source-file containment.
                    hass_core=self.__hass_core,
                    app_path=config.app_path,
                    # generic fire_event tool (config-gated in the MCP
                    # layer). None when HA is not configured.
                    fire_event=self.__fire_event if self.__hass_core is not None else None,
                ),
                webapi_config,
            )
        else:
            self.__webapi = None
            _logcore.warning("")
            _logcore.warning("=" * 80)
            _logcore.warning("  WEB API SERVER IS DISABLED")
            _logcore.warning("  Both GraphQL and webhooks are disabled in config.yml.")
            _logcore.warning("  Set 'webapi.graphql.enabled' or 'webapi.webhooks.enabled' to true to enable.")
            _logcore.warning("=" * 80)
            _logcore.warning("")

        # attachable async console. Opt-in and disabled by default.
        # The server binds a UNIX socket on start(); construction here only
        # captures config so start()/stop() can manage its lifecycle.
        self.__shell_server: ShellServer | None = None
        if config.shell.enabled:
            self.__shell_server = ShellServer(self, config.shell.socket_path)

    async def start(self) -> None:
        """Start the App Engine and its dependent services."""
        _logcore.info("Starting Scheduling Engine")
        # launch the write-behind flush loop (needs a running loop).
        if self.__history_persistence is not None:
            self.__history_persistence.start()
            _logcore.info("persistent run/log history enabled")
        if self.__loop_monitor is not None:
            self.__loop_monitor.start()
        self.__event_listener.start()
        self.__callback_register.start()
        # launch the MQTT connection loop (reconnects with backoff;
        # replays subscriptions on every reconnect). No-op when not configured.
        if self.__mqtt_core is not None:
            self.__mqtt_core.start()
        if self.__webapi is not None:
            self.__webapi.start()
        if self.__secrets_watcher is not None:
            self.__secrets_watcher.start()
        if self.__hass_core is not None:
            await self.__hass_core.start()

        # register the internal Domovoy Health app when HA is
        # enabled and health_device is not disabled. Registered after HA starts
        # so ServEnts service calls succeed on first update.
        config = get_main_config()
        if config.hass_enabled and config.health_device.enabled:
            await self.__register_health_app(config.health_device)

        # schedule daily error digest if enabled
        if config.notifications.error_digest and config.notifications.error_digest.enabled:
            self.__schedule_error_digest(config)

        # start the console last, once apps/HA exist so the first
        # attached session sees a live namespace. A bind failure (bad path, stale
        # non-socket file) is logged and the console is disabled — it must never
        # prevent the engine from running user apps.
        if self.__shell_server is not None:
            try:
                await self.__shell_server.start()
            except OSError as e:
                _logcore.exception("Attachable console failed to start; continuing without it: {e}", e=e)
                self.__shell_server = None

    def __on_event_loop_blocked(self, stall: LoopStall) -> None:
        # runs on the loop thread from the monitor's heartbeat.
        sample = stall.sample
        wrapper = sample.wrapper if sample is not None else None
        location = sample.location if sample is not None else None
        stack = sample.stack if sample is not None else "(no stack sample: the stall ended before it was sampled)"

        if wrapper is None:
            # A saturated loop, GC pauses, module imports during (re)load,
            # engine internals. Logged, but not pushed: there is no single app
            # to point at.
            reason = "busy with many callbacks, not one blocking call" if stall.busy else "not attributed to an app"
            _logcore.warning(
                "Event loop was blocked for {duration:.2f}s ({reason}); first sample at {location}\n{stack}",
                duration=stall.duration_seconds,
                reason=reason,
                location=location or "(unknown)",
                stack=stack,
            )
            return

        wrapper.event_loop_blocks += 1
        wrapper.event_loop_blocked_seconds += stall.duration_seconds
        wrapper.logger.error(
            "BLOCKED THE EVENT LOOP for {duration:.2f}s at {location} (callback {callback_id}). "
            "No other app can run while this code blocks; use an async API or "
            "self.utils.run_in_executor for blocking calls. Stack sampled during the stall:\n{stack}",
            duration=stall.duration_seconds,
            location=location or "(unknown)",
            callback_id=sample.callback_id if sample is not None else None,
            stack=stack,
        )

        if not get_main_config().loop_monitor.notify:
            return
        run_and_forget_task(
            self.__failure_notifier.notify_event_loop_blocked(
                hass_core=self.__hass_core,
                app_name=wrapper.app_name,
                duration_seconds=stall.duration_seconds,
                location=location,
            ),
            name="domovoy_event_loop_blocked_notification",
        )

    async def stop(self) -> None:
        self.__health_app = None  # drop reference before termination
        loop_monitor = getattr(self, "_AppEngine__loop_monitor", None)
        if loop_monitor is not None:
            loop_monitor.stop()
        # cancel the error digest task
        digest_task = getattr(self, "_error_digest_task", None)
        if digest_task is not None and not digest_task.done():
            digest_task.cancel()
        # stop the console first so no new statement can touch apps
        # mid-teardown, and the socket file is removed promptly. getattr-guarded so
        # a partially-constructed test engine (AppEngine.__new__ without __init__)
        # is a no-op, matching the watchdog/health-update convention.
        shell_server = getattr(self, "_AppEngine__shell_server", None)
        if shell_server is not None:
            await shell_server.stop()
            self.__shell_server = None
        # cancel any pending watchdog retries before tearing apps down
        # so a scheduled restart cannot fire mid-shutdown.
        await self.__watchdog.stop()
        if self.__secrets_watcher is not None:
            self.__secrets_watcher.stop()
        await self.terminate_all_apps_before_engine_stop()
        # Flush any startup/reload failure burst while HA is still connected,
        # cancelling the notifier's debounce task so none survives shutdown.
        failure_notifier = getattr(self, "_AppEngine__failure_notifier", None)
        if failure_notifier is not None:
            await failure_notifier.flush_pending()
        if self.__webapi is not None:
            await self.__webapi.stop()
        self.__callback_register.stop()
        self.__event_listener.stop()
        if self.__hass_core is not None:
            await self.__hass_core.stop()
        # tear the MQTT connection loop down after apps are gone so
        # no late callback observes a half-closed client. getattr-guarded so a
        # partially-constructed test engine (AppEngine.__new__ without __init__)
        # is a no-op, matching the shell-server convention above.
        mqtt_core = getattr(self, "_AppEngine__mqtt_core", None)
        if mqtt_core is not None:
            await mqtt_core.stop()
        await self.__http_core.stop()
        # stop the write-behind flush loop and do a final drain
        # BEFORE the storage DB closes (the final flush needs it open). Detach the
        # ring-buffer sink and clear the module singleton so no late log emit or
        # record site touches a stopping service. getattr-guarded so a partially
        # constructed test engine is a no-op, matching the conventions above.
        history_persistence = getattr(self, "_AppEngine__history_persistence", None)
        if history_persistence is not None:
            from domovoy.core.logging import get_ring_buffer_handler  # noqa: PLC0415

            get_ring_buffer_handler().set_history_sink(None)
            clear_history_persistence()
            await history_persistence.stop()
        await self.__storage_core.stop()

    async def __register_health_app(self, health_config: HealthDeviceConfigAlias) -> None:
        """Register the internal Domovoy Health app.

        Uses the ``health_config`` to build a ``HealthDeviceConfig`` and
        registers ``DomovoyHealthApp`` with the engine as an internal app
        (bypasses the ``app_suffix`` file check by passing ``__file__``).

        Errors during initialization mark the health app FAILED; they are
        logged and never surface to the caller so an invalid ServEnts
        component never blocks user apps.
        """
        # Lazy import to avoid a circular import at module load time.
        from domovoy.core.health_device import (  # noqa: PLC0415
            HEALTH_APP_NAME,
            DomovoyHealthApp,
            HealthDeviceConfig,
        )

        hd_config = HealthDeviceConfig(
            device_name=health_config.device_name,
            update_interval_seconds=health_config.update_interval_seconds,
        )

        result = await self.register_app(
            app_class=DomovoyHealthApp,
            app_name=HEALTH_APP_NAME,
            app_path=__file__,  # internal — engine owns this file
            config=hd_config,
            logging_config_name="domovoy_health",
        )

        if result.success:
            registration = self.__app_registrations.get(HEALTH_APP_NAME)
            if registration is not None and registration.active_instance is not None:
                self.__health_app = registration.active_instance.app
                _logcore.info("Domovoy Health device registered")
        else:
            _logcore.warning(
                "Domovoy Health device failed to register: {reason}. Engine and user apps are unaffected.",
                reason=result.message,
            )

    def __schedule_error_digest(self, config: object) -> None:
        """Schedule the daily error digest callback.

        This runs at the configured time each day, groups errors from the ring
        buffer, and sends a digest via the notification channels.  It is safe
        to call when HA is disabled or the notifier is not available.
        """
        import asyncio  # noqa: PLC0415
        import datetime  # noqa: PLC0415

        # Parse time HH:MM from config
        digest_config = config.notifications.error_digest  # type: ignore[attr-defined]
        time_parts = digest_config.time.split(":")
        hour = int(time_parts[0])
        minute = int(time_parts[1])

        # Create a coroutine that runs the digest loop.
        async def _digest_loop() -> None:
            while True:
                now = datetime.datetime.now(tz=datetime.UTC)
                scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if now >= scheduled:
                    # If the scheduled time already passed today, schedule for tomorrow.
                    scheduled += datetime.timedelta(days=1)

                wait_seconds = (scheduled - now).total_seconds()
                try:
                    await asyncio.sleep(wait_seconds)
                    await self.__send_error_digest()
                except Exception as e:
                    _logcore.exception("error digest loop failed: {error}", error=e)
                    # Wait 1 minute before retrying on failure
                    await asyncio.sleep(60)

        # Start the loop as a background task.
        try:
            # Store the task reference so it's not garbage collected and can be
            # cancelled on engine stop.
            self._error_digest_task = asyncio.create_task(_digest_loop())
            _logcore.info("error digest scheduled for {time} UTC", time=digest_config.time)
        except Exception as e:
            _logcore.warning("failed to schedule error digest: {error}", error=e)

    async def __send_error_digest(self) -> None:
        """Send the daily error digest."""
        # Lazy import to avoid circular dependencies.
        from domovoy.core.failure_notifications import (  # noqa: PLC0415
            group_errors_by_app,
        )
        from domovoy.core.logging import (  # noqa: PLC0415
            get_logger,
            get_ring_buffer_handler,
        )

        logger = get_logger("domovoy.core.engine.error_digest")
        config = get_main_config()
        digest_config = config.notifications.error_digest

        if not digest_config or not digest_config.enabled:
            return

        # Fetch errors from the ring buffer within the lookback window.
        import logging  # noqa: PLC0415

        min_level_value = getattr(logging, digest_config.min_level, logging.ERROR)
        ring_buffer = get_ring_buffer_handler()
        entries = ring_buffer.get_entries(min_level=min_level_value, limit=10000)

        # Group errors by app.
        digest = group_errors_by_app(entries, hours=digest_config.lookback_hours)

        # Send via the notifier.
        if digest:
            logger.info("sending error digest for {count} apps", count=len(digest))
        try:
            await self.__failure_notifier.send_error_digest(
                hass_core=self.__hass_core,
                digest=digest,
            )
        except Exception as e:
            logger.exception("error digest send failed: {error}", error=e)

    def notify_health_update(self) -> None:
        """Schedule an immediate health-device sensor push.

        Called by the engine after app status transitions and reload events so
        the health device reflects reality without waiting for the periodic timer.
        Safe to call when health_device is disabled, not yet running, or when
        the engine was constructed partially (e.g. in tests) — it becomes a
        no-op in all those cases.
        """
        # Use getattr with a default so partial engine constructions (tests
        # that call AppEngine.__new__ without __init__) do not AttributeError.
        health_app = getattr(self, "_AppEngine__health_app", None)
        if health_app is None:
            return
        try:
            health_app.schedule_update()
        except Exception as exc:
            _logcore.debug(
                "Could not schedule health update (app may be restarting): {error}",
                error=exc,
            )

    async def __get_all_apps_by_name(self) -> dict[str, AppWrapper]:
        return {
            name: registration.active_instance
            for name, registration in self.__app_registrations.items()
            if registration.active_instance is not None
        }

    async def __get_failed_app_infos(self) -> list[dict[str, Any]]:
        """Return minimal info for apps that failed with no live instance.

        These are absent from ``__get_all_apps_by_name`` (which only returns apps
        with a live ``active_instance``), so MCP tools that key off that map —
        ``find_failing_apps`` / ``get_engine_stats`` — would otherwise miss an app
        that failed during ``initialize()``. Mirrors the ``failed`` marker that
        ``get_stats()`` uses for the health device / startup summary.
        """
        return [
            {
                "app_name": registration.app_name,
                "class_name": registration.app_class.__name__,
                "filepath": registration.app_path,
                "module_name": registration.app_class.__module__,
                "status": str(AppStatus.FAILED),
            }
            for registration in self.__app_registrations.values()
            if registration.active_instance is None and registration.failed
        ]

    async def get_all_apps_by_name_for_health(self) -> dict[str, AppWrapper]:
        """Return all running app wrappers.

        Used by ``DomovoyHealthApp._do_update`` to compute total callback count.
        Public so the health module can call it without name-mangled private access.
        """
        return await self.__get_all_apps_by_name()

    def __get_app_lock(self, app_name: str) -> asyncio.Lock:
        lock = self.__app_locks.get(app_name)
        if lock is None:
            lock = asyncio.Lock()
            self.__app_locks[app_name] = lock
        return lock

    def schedule_app_registration(
        self,
        *,
        app_class: type[AppBase[Any]],
        app_name: str,
        app_path: str,
        config: AppConfigBase | None,
        logging_config_name: str | None,
        watchdog: bool = True,
    ) -> None:
        """Start ``register_app`` from synchronous module-import code.

        The task is tracked so a reload can wait for the apps its import
        registered before reporting which of them came up.
        """
        task = run_and_forget_task(
            self.register_app(
                app_class=app_class,
                app_name=app_name,
                app_path=app_path,
                config=config,
                logging_config_name=logging_config_name,
                watchdog=watchdog,
            ),
            name=f"app_{app_name}_registration",
        )
        self.__pending_registrations.add(task)
        task.add_done_callback(self.__pending_registrations.discard)

    async def wait_for_pending_registrations(self) -> None:
        """Wait for the registrations scheduled so far to finish.

        Callers bound this with ``asyncio.timeout``. Cancelling ``asyncio.wait``
        leaves the awaited tasks running, so an app slow to initialize keeps
        starting after the caller gives up.
        """
        pending = set(self.__pending_registrations)
        if pending:
            await asyncio.wait(pending)

    async def register_app(
        self,
        app_class: type[AppBase[Any]],
        app_name: str,
        app_path: str,
        config: AppConfigBase | None,
        logging_config_name: str | None,
        *,
        watchdog: bool = True,
    ) -> AppActionResult:
        app_name_for_log = f"{app_class.__name__}.{app_name}"
        _logcore.info("Registering app: {app_name} in AppEngine", app_name=app_name_for_log)

        if not isinstance(app_class, type) or not issubclass(app_class, AppBase):
            message = f"{app_name_for_log} app_class must be a subclass of AppBase"
            _logcore.error(message)
            return AppActionResult(success=False, message=message)

        if config is not None and not isinstance(config, AppConfigBase):
            message = f"{app_name_for_log} config must be an instance of AppConfigBase or None"
            _logcore.error(message)
            return AppActionResult(success=False, message=message)

        async with self.__get_app_lock(app_name):
            if app_name in self.__app_registrations:
                registration = self.__app_registrations[app_name]
                if registration.active_instance is not None:
                    message = f"{app_name_for_log} is already registered and running. Choose a different name."
                    _logcore.error(
                        "{app_name} is already registered and running. Choose a different name.",
                        app_name=app_name_for_log,
                    )
                    return AppActionResult(success=False, message=message)

                _logcore.warning(
                    "{app_name} is already registered but not running. Registration will be replaced.",
                    app_name=app_name_for_log,
                )
                # Remove the stale registration from its path bucket so it does
                # not accumulate. __hash__ is by app_name, so discard
                # finds it regardless of other mutated fields.
                stale_path_apps = self.__apps_by_path.get(registration.app_path)
                if stale_path_apps is not None:
                    stale_path_apps.discard(registration)
                    if not stale_path_apps:
                        del self.__apps_by_path[registration.app_path]

            if config is None:
                config = EmptyAppConfig()

            app_registration = AppRegistration(
                app_class=app_class,
                app_name=app_name,
                app_path=app_path,
                config=config,
                logging_config_name=logging_config_name or "apps",
                active_instance=None,
                watchdog=watchdog,
            )

            if app_registration.app_path not in self.__apps_by_path:
                self.__apps_by_path[app_registration.app_path] = set()

            self.__apps_by_path[app_registration.app_path].add(app_registration)
            self.__app_registrations[app_name] = app_registration

            await self.__start_app_unlocked(app_registration)

        wrapper = self.__app_registrations[app_name].active_instance
        if wrapper is None or wrapper.status != AppStatus.RUNNING:
            return AppActionResult(success=False, message=f"{app_name_for_log} failed to start")
        return AppActionResult(success=True, message=f"{app_name_for_log} registered")

    async def __start_app(self, app_registration: AppRegistration) -> None:
        async with self.__get_app_lock(app_registration.app_name):
            await self.__start_app_unlocked(app_registration)

    async def __start_app_unlocked(self, app_registration: AppRegistration) -> None:
        wrapper: AppWrapper | None = None
        # A fresh start attempt clears any prior failed marker; it is set again
        # below only if this attempt fails.
        app_registration.failed = False
        try:
            wrapper = self.__build_app_instance(app_registration)
            await self.__initialize_app(wrapper)
        except Exception as e:
            logger = wrapper.logger if wrapper is not None else _logcore
            logger.exception(
                "Error when initializing app: {app_name}",
                e,
                app_name=app_registration.get_app_name_for_logs(),
            )
            # push a failure notification before terminating so the
            # notification fires even if termination itself raises.
            from domovoy.core.reload_history import first_error_line  # noqa: PLC0415

            await self.__failure_notifier.notify_app_failed(
                hass_core=self.__hass_core,
                app_name=app_registration.app_name,
                app_name_for_logs=app_registration.get_app_name_for_logs(),
                phase="initialize",
                error_summary=first_error_line(e),
            )
            # push an immediate health-device update so the failed
            # app is reflected in the sensor counts without waiting for the timer.
            # Only meaningful for user apps; the health app itself is excluded.
            if app_registration.app_name != "domovoy_health":
                self.notify_health_update()
            await self.__terminate_app_unlocked(app_registration)
            # Mark the registration FAILED *after* termination (which clears
            # active_instance) so get_stats()/health device/startup summary keep
            # reporting the failure instead of counting it as TERMINATED.
            app_registration.failed = True
            # hand the FAILED app to the watchdog AFTER termination
            # so the retry it may schedule sees a cleaned-up registration. The
            # watchdog ignores failures its own in-progress restart produced (via
            # the restart_in_progress guard) so a failed watchdog restart does
            # not re-enter as a fresh independent failure. getattr-guarded so a
            # partially-constructed test engine (AppEngine.__new__ without full
            # __init__) is a no-op, matching notify_health_update's convention.
            watchdog = getattr(self, "_AppEngine__watchdog", None)
            if watchdog is not None:
                watchdog.on_app_failed(app_registration.app_name)

    def __build_app_instance(self, app_registration: AppRegistration) -> AppWrapper:
        _logcore.trace(
            "Initializing AppWrapper for {app_name}",
            app_name=app_registration.get_app_name_for_logs(),
        )
        wrapper = AppWrapper(
            config=app_registration.config,
            app_name=app_registration.app_name,
            class_name=app_registration.app_class.__name__,
            module_name=app_registration.app_class.__module__,
            filepath=app_registration.app_path,
            status=AppStatus.CREATED,
            logging_config_name=app_registration.logging_config_name,
            app_name_for_logs=app_registration.get_app_name_for_logs(),
        )

        wrapper.logger.trace(
            "Initializing Modules for {app_name}",
            app_name=app_registration.get_app_name_for_logs(),
        )

        logmodule = LoggerPlugin("log", wrapper)
        wrapper.register_plugin(logmodule, logmodule.name)

        meta = MetaPlugin(
            "meta",
            wrapper,
            lambda: self.__reload_app(app_registration),
        )
        wrapper.register_plugin(meta, meta.name)

        hass = HassPlugin("hass", wrapper, self.__hass_core)
        wrapper.register_plugin(hass, hass.name)

        callbacks = CallbacksPlugin(
            "callbacks",
            wrapper,
            self.__callback_register,
        )
        wrapper.register_plugin(callbacks, callbacks.name)

        conditions = ConditionsPlugin("conditions", wrapper)
        wrapper.register_plugin(conditions, conditions.name)
        apps_plugin = AppsPlugin("apps", wrapper, self.__callback_register)
        wrapper.register_plugin(apps_plugin, apps_plugin.name)

        servents = ServentsPlugin("servents", wrapper)
        wrapper.register_plugin(servents, servents.name)

        http = HttpPlugin("http", wrapper, self.__http_core)
        wrapper.register_plugin(http, http.name)

        notify = NotifyPlugin("notify", wrapper, self.__notify_core)
        wrapper.register_plugin(notify, notify.name)

        llm = LlmPlugin("llm", wrapper, self.__llm_core)
        wrapper.register_plugin(llm, llm.name)

        mqtt = MqttPlugin("mqtt", wrapper, self.__mqtt_core, self.__callback_register)
        wrapper.register_plugin(mqtt, mqtt.name)

        storage = StoragePlugin("storage", wrapper, self.__storage_core)
        wrapper.register_plugin(storage, storage.name)

        utils = UtilsPlugin("utils", wrapper)
        wrapper.register_plugin(utils, utils.name)

        time = TimePlugin("time", wrapper)
        wrapper.register_plugin(time, time.name)

        tasks = TasksPlugin("tasks", wrapper)
        wrapper.register_plugin(tasks, tasks.name)
        # keep a typed reference so the engine can cancel all
        # owned background tasks during teardown without a generic plugin lookup.
        wrapper.tasks_plugin = tasks

        wrapper.logger.trace(
            "Preparing all plugins for app {app_name}",
            app_name=app_registration.get_app_name_for_logs(),
        )
        wrapper.prepare_all_plugins()

        bind_secret_refs(app_registration.config, self.__secrets_vault)

        wrapper.logger.trace(
            "Creating instance of class {class_name} for app {app_name}",
            app_name=app_registration.get_app_name_for_logs(),
            class_name=app_registration.app_class.__name__,
        )
        wrapper.app = app_registration.app_class(
            app_registration.config,
            meta,
            logmodule,
            callbacks,
            hass,
            conditions,
            apps_plugin,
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

        self.__app_registrations[app_registration.app_name].active_instance = wrapper

        return wrapper

    async def __initialize_app(self, wrapper: AppWrapper) -> None:
        # Scope the context logger to this call so it does not leak into
        # subsequent core-engine work sharing the same task context.
        token = context_logger.set(wrapper.logger)
        try:
            wrapper.logger.info(
                "Calling initialize() for {app_name}",
                app_name=wrapper.get_app_name_for_logs(),
            )
            wrapper.status = AppStatus.INITIALIZING
            try:
                # create declarative servent entities (class-level
                # descriptors) CONCURRENTLY and bind them onto the instance
                # BEFORE initialize() runs, so the app can use self.<attr> from
                # the first line of initialize(). A creation failure raises here
                # and marks the app FAILED, naming the offending descriptor —
                # same failure semantics as an exception inside initialize().
                # Runs after INITIALIZING is set so the plugin's startup polling
                # path (status != RUNNING) applies during mass startup.
                servents_plugin = wrapper.get_plugin(ServentsPlugin, "servents")
                if servents_plugin is not None:
                    await servents_plugin.create_declared_entities(wrapper.app)

                # Call only the app's own initialize(). The documented mixin pattern
                # has each initialize() chain to super().initialize() itself, so the
                # engine must NOT walk the base chain a second time here.
                await wrapper.app.initialize()
            except Exception:
                wrapper.status = AppStatus.FAILED
                raise
            wrapper.status = AppStatus.RUNNING
            self.__callback_register.register_all_callbacks(wrapper)
            # register any method-level declarative callbacks
            # (``@on_state``, ``@daily``, etc.) AFTER initialize() returns so
            # that self.config and all plugins are available for lambda
            # resolution, and AFTER the status transitions to RUNNING so the
            # normal callbacks plugin methods may use the entity-existence warn
            # helper safely.
            from domovoy.applications.decorators import _register_declarative_callbacks  # noqa: PLC0415

            _register_declarative_callbacks(wrapper.app)
            # log one compact block describing what the app
            # registered (listeners, schedules with next fire, webhooks,
            # actions, entities) — AFTER declarative callbacks are registered
            # and scheduler jobs exist so next-fire times are available.
            wrapper.logger.debug(
                "{summary}",
                summary=build_app_registration_summary(wrapper),
            )
            wrapper.logger.trace(
                "Initialization complete for {app_name}",
                app_name=wrapper.get_app_name_for_logs(),
            )
        finally:
            context_logger.reset(token)

    async def __finalize_app(self, app_registration: AppRegistration) -> None:
        wrapper = app_registration.active_instance

        if wrapper is None:
            _logcore.error(
                "Tried to finalize app {app_name} which is not running",
                app_name=app_registration.get_app_name_for_logs(),
            )
            return

        wrapper.logger.info(
            "Calling finalize() for {app_name}",
            app_name=wrapper.get_app_name_for_logs(),
        )
        try:
            await wrapper.app.finalize()
        except Exception as e:
            wrapper.logger.exception(
                "Error while calling finalize() for app {app_name}",
                e,
                app_name=wrapper.get_app_name_for_logs(),
            )

    async def __terminate_app(
        self,
        app_registration: AppRegistration,
        *,
        mark_entities_unavailable: bool = True,
    ) -> None:
        async with self.__get_app_lock(app_registration.app_name):
            await self.__terminate_app_unlocked(
                app_registration,
                mark_entities_unavailable=mark_entities_unavailable,
            )

    async def __terminate_app_unlocked(
        self,
        app_registration: AppRegistration,
        *,
        mark_entities_unavailable: bool = True,
    ) -> None:
        app_name_for_logs = app_registration.get_app_name_for_logs()

        wrapper: AppWrapper | None = app_registration.active_instance

        if wrapper is None:
            _logcore.warning(
                "Tried to terminate {app_name} but it is not running",
                app_name=app_name_for_logs,
            )
            return

        wrapper.logger.trace(
            "Terminating {app_name}",
            app_name=app_name_for_logs,
        )

        # Scope the context logger to this call so it does not leak into the
        # next app being terminated in a batch loop.
        token = context_logger.set(wrapper.logger)
        try:
            self.__callback_register.cancel_all_callbacks(wrapper)
            # cancel all app-owned background tasks before
            # finalize() so the app's cleanup code does not race with a
            # still-running background loop.
            if wrapper.tasks_plugin is not None:
                wrapper.tasks_plugin.cancel_all()  # type: ignore[attr-defined]
            # Cancel any local resources held by servent entities (e.g. a
            # controllable entity's pending no-ack timer) so they cannot fire
            # after the app is gone. Not HA-gated — these are local asyncio
            # handles independent of the connection state.
            self.__cleanup_app_entities(wrapper)
            wrapper.status = AppStatus.FINALIZING
            await self.__finalize_app(app_registration)
            wrapper.status = AppStatus.TERMINATED
            app_name_for_logs = wrapper.get_app_name_for_logs()
            # the app is dead — its servent entities must stop
            # showing stale healthy values on the dashboard. The engine (not the
            # dead app) performs the availability write over its own HA
            # connection. Runs before __clear_app_instance so the entity
            # inventory is still reachable. Skipped on whole-engine shutdown
            # (mark_entities_unavailable=False), where flagging everything
            # unavailable would be pointless noise. On hot reload the restarted
            # app re-creates its entities, which resets availability back on.
            if mark_entities_unavailable:
                await self.__mark_app_entities_unavailable(wrapper)
            self.__clear_app_instance(app_registration)
            wrapper.logger.trace(
                "Terminated {app_name}",
                app_name=app_name_for_logs,
            )
        finally:
            context_logger.reset(token)

    def __cleanup_app_entities(self, wrapper: AppWrapper) -> None:
        """Cancel local (non-callback) resources held by a wrapper's servents.

        Runs on every termination/reload regardless of HA state — the resources
        (e.g. a controllable entity's ``call_later`` ack timer) are local asyncio
        handles. Never raises: a servent cleanup hiccup must not stall teardown.
        """
        servents_plugin = wrapper.get_plugin(ServentsPlugin, "servents")
        if servents_plugin is None:
            return
        for entity in servents_plugin.get_owned_entities():
            try:
                entity.cleanup()
            except Exception as e:  # cleanup must never break teardown
                wrapper.logger.debug(
                    "Error cleaning up servent entity during termination: {error}",
                    error=e,
                )

    async def __mark_app_entities_unavailable(self, wrapper: AppWrapper) -> None:
        """Mark every servent entity owned by ``wrapper`` unavailable in HA.

        Correctness constraints:

        - The owning app is dead, so the write is issued by the engine using the
          engine-level HA connection, not app code.
        - HA being down or disconnected must never raise here: a failed write is
          logged and swallowed so app termination / reload never stalls.
        - Entities that opted out (``creation_config.auto_unavailable=False``)
          are left untouched.
        - Entities already flagged unavailable are skipped to avoid redundant
          service calls.
        """
        hass_core = self.__hass_core
        if hass_core is None:
            # No HA integration — servent entities don't exist to flag.
            return

        servents_plugin = wrapper.get_plugin(ServentsPlugin, "servents")
        if servents_plugin is None:
            return

        entities = [
            entity
            for entity in servents_plugin.get_owned_entities()
            if entity.auto_unavailable and not entity.is_unavailable()
        ]
        if not entities:
            return

        if not hass_core.is_connected():
            wrapper.logger.debug(
                "Home Assistant is not connected; skipping auto-unavailable for "
                "{count} servent entities of {app_name}.",
                count=len(entities),
                app_name=wrapper.get_app_name_for_logs(),
            )
            return

        for entity in entities:
            servent_id = entity.entity_config.servent_id
            try:
                await hass_core.call_service(
                    domain="servents",
                    service="update_state",
                    service_data={"servent_id": servent_id, "available": False},
                )
                entity._is_unavailable = True  # noqa: SLF001 - engine owns the write for a dead app
            except Exception as e:  # HA down must not stall termination
                wrapper.logger.warning(
                    "Failed to mark servent entity `{servent_id}` unavailable after app "
                    "{app_name} stopped; leaving its last state. {error}",
                    servent_id=servent_id,
                    app_name=wrapper.get_app_name_for_logs(),
                    error=e,
                )

    async def __reload_app(self, registration: AppRegistration) -> None:
        app_name_for_logs = registration.get_app_name_for_logs()

        # an in-process restart (manual via MCP/GraphQL/meta.restart_app,
        # or an HA-reconnect batch restart) is fresh user/engine intent, so it
        # cancels any pending watchdog retry and resets the app's backoff. It is a
        # no-op while the watchdog itself is driving this restart (guarded by
        # restart_in_progress), so the watchdog keeps ownership of its episode.
        # getattr-guarded so partially-constructed test engines are a no-op.
        watchdog = getattr(self, "_AppEngine__watchdog", None)
        if watchdog is not None:
            watchdog.on_manual_restart(registration.app_name)

        async with self.__get_app_lock(registration.app_name):
            wrapper = registration.active_instance
            logger = wrapper.logger if wrapper is not None else _logcore
            logger.info(
                "Reloading app: {app_name}",
                app_name=app_name_for_logs,
            )
            await self.__terminate_app_unlocked(registration)
            await self.__start_app_unlocked(registration)

    def __clear_app_instance(self, registration: AppRegistration) -> None:
        wrapper = registration.active_instance
        logger = wrapper.logger if wrapper is not None else _logcore
        logger.trace(
            "Clearing active instance for {app_name}",
            app_name=registration.get_app_name_for_logs(),
        )
        self.__app_registrations[registration.app_name].active_instance = None

    async def restart_app(self, app_name: str) -> AppActionResult:
        registration = self.__app_registrations.get(app_name)
        if registration is None:
            return AppActionResult(success=False, message=f"App {app_name!r} not found")
        await self.__reload_app(registration)

        wrapper = registration.active_instance
        if wrapper is None or wrapper.status != AppStatus.RUNNING:
            return AppActionResult(
                success=False,
                message=f"App {app_name!r} failed to start after restart",
            )
        return AppActionResult(success=True, message=f"App {app_name!r} restarted")

    async def __fire_event(self, event: str, data: dict[str, Any]) -> None:
        """Fire a custom event on the HA bus for the MCP fire_event tool.

        Guarded by the caller (only wired when HA is configured); raises if HA is
        disconnected so the MCP layer surfaces a structured error.
        """
        if self.__hass_core is None:
            from domovoy.core.errors import DomovoyError  # noqa: PLC0415

            msg = "Home Assistant is not configured"
            raise DomovoyError(msg)
        await self.__hass_core.fire_event(event, data)

    def set_reload_on_demand_callable(
        self,
        reload_callable: Callable[[str], Awaitable[ReloadResult]],
    ) -> None:
        """Register the DependencyTracker's on-demand reload entrypoint.

        The tracker is constructed after the engine (and after the web API), so
        it injects its ``reload_on_demand`` here once it exists. This lets the
        GraphQL ``reloadFile``/``reloadApp`` mutations and the MCP reload tool
        route through the exact same ``process_file_changed`` path as the file
        watcher.
        """
        self.__reload_on_demand_callable = reload_callable

    async def reload_on_demand(self, target: str) -> ReloadResult:
        """Trigger a hot reload for a file path or app name.

        Delegates to the DependencyTracker's file-watch reload path so on-demand
        reloads and file-triggered reloads are byte-for-byte the same cascade.
        Raises ``DomovoyError`` if no tracker is wired (e.g. hot reload disabled).
        """
        if self.__reload_on_demand_callable is None:
            from domovoy.core.errors import DomovoyError  # noqa: PLC0415

            msg = "Reload-on-demand is not available: no DependencyTracker is wired to this engine"
            raise DomovoyError(msg)
        return await self.__reload_on_demand_callable(target)

    def next_reload_id(self) -> int:
        """Return the next monotonic reload id.

        Used by the DependencyTracker to label each reload cascade "Reload #N".
        """
        self.__reload_counter += 1
        return self.__reload_counter

    def get_app_registrations_by_name(self) -> dict[str, AppRegistration]:
        """Return a copy of the app-name -> registration map.

        Used by reload-on-demand to resolve an app name to its source file.
        """
        return dict(self.__app_registrations)

    def get_app_names_for_files(self, paths: list[str]) -> list[str]:
        """Return the app names currently registered from any of ``paths``.

        Called *before* a reload terminates apps, so the DependencyTracker knows
        which apps a change is about to affect even after they leave the registry.
        """
        names: set[str] = set()
        for path in paths:
            registrations = self.__apps_by_path.get(path)
            if registrations is None:
                continue
            names.update(reg.app_name for reg in registrations)
        return sorted(names)

    def get_app_statuses(self, app_names: list[str]) -> dict[str, str | None]:
        """Snapshot the current lifecycle status of each named app.

        Returns ``None`` for an app that is not registered (e.g. its file was
        deleted) and the status string otherwise. An app whose registration
        exists but has no active instance reports ``terminated``.
        """
        statuses: dict[str, str | None] = {}
        for name in app_names:
            registration = self.__app_registrations.get(name)
            if registration is None:
                statuses[name] = None
            elif registration.active_instance is None:
                statuses[name] = str(AppStatus.TERMINATED)
            else:
                statuses[name] = str(registration.active_instance.status)
        return statuses

    def get_last_error_line(self, app_name: str) -> str | None:
        """Return the most recent ERROR-or-worse log line for ``app_name``.

        Best-effort helper for reload event first-error lines; returns ``None``
        when no ring buffer is available or nothing matches.
        """
        try:
            from logging import ERROR  # noqa: PLC0415

            from domovoy.core.logging import get_ring_buffer_handler  # noqa: PLC0415

            entries = get_ring_buffer_handler().get_entries(
                app_name=app_name,
                min_level=ERROR,
                limit=1,
            )
        except Exception:
            return None
        if not entries:
            return None
        return entries[0].message.splitlines()[0] if entries[0].message else None

    def record_reload_event(self, event: ReloadEvent) -> None:
        """Append a reload event to history and notify on regressions.

        The single reload summary line is logged here so both file-watch and
        on-demand reloads produce identical output. Regression notification
        (was RUNNING, now FAILED) is emitted as a WARNING and, when HA is
        enabled, also pushed as a persistent_notification via failure notifications.

        also schedules an immediate health-device push so that the
        ``last_reload`` sensor and app counts update without waiting for the
        periodic fallback timer.
        """
        self.__reload_history.append(event)
        # durably persist the reload event (write-behind, no-op when
        # history persistence is disabled).
        persistence = get_history_persistence()
        if persistence is not None:
            persistence.record_reload_event(event)
        _logcore.info(event.summary_line())
        # push health metrics after every reload.
        self.notify_health_update()
        # a reload is fresh code / user intent. Reset watchdog state
        # for every app the cascade touched (cancelling any pending retry so it
        # never fights the reload pipeline), then re-arm from a clean slate any
        # app the reload left FAILED — no double counting of the reload failure.
        # getattr-guarded so partially-constructed test engines are a no-op.
        watchdog = getattr(self, "_AppEngine__watchdog", None)
        if watchdog is not None:
            touched = list(dict.fromkeys([*event.apps_terminated, *(o.app_name for o in event.app_outcomes)]))
            failed = [o.app_name for o in event.failed_apps]
            watchdog.on_reload_event(touched, failed)

        if not get_main_config().reload_history.notify_on_regression:
            return

        regressed = event.regressed_apps
        if not regressed:
            return

        _logcore.warning(
            "Reload regression: {count} app(s) went RUNNING -> FAILED: {details}",
            count=len(regressed),
            details="; ".join(
                f"{o.app_name} ({o.first_error_line})" if o.first_error_line else o.app_name for o in regressed
            ),
        )

        # push HA notifications for each regressed app. Fire as a
        # background task so the sync record_reload_event never blocks and HA
        # errors never surface to the reload pipeline.
        for outcome in regressed:
            run_and_forget_task(
                self.__failure_notifier.notify_app_failed(
                    hass_core=self.__hass_core,
                    app_name=outcome.app_name,
                    app_name_for_logs=outcome.app_name,
                    phase="reload",
                    error_summary=outcome.first_error_line,
                    timestamp=event.timestamp,
                ),
                name=f"reload_notify_{outcome.app_name}",
            )

    def get_reload_history(self, limit: int | None = None) -> list[ReloadEvent]:
        """Return recent reload events, newest first."""
        return self.__reload_history.recent(limit)

    def get_last_reload(self) -> ReloadEvent | None:
        """Return the most recent reload event, or ``None`` (health-device hook)."""
        return self.__reload_history.latest()

    async def terminate_app_from_files(
        self,
        paths: list[str],
        *,
        remove_from_registry: bool = True,
    ) -> None:
        _logcore.trace(
            "Building list of apps for termination from path(s): {paths}",
            paths=paths,
        )

        app_names_to_terminate_set: set[AppRegistration] = set()
        for path in paths:
            if path not in self.__apps_by_path:
                continue

            app_names_to_terminate_set.update(self.__apps_by_path[path])

        app_names_to_terminate = list(app_names_to_terminate_set)

        await self.__terminate_multiple_apps(
            app_names_to_terminate,
            remove_from_app_registry=remove_from_registry,
        )

    async def terminate_all_apps_before_engine_stop(self) -> None:
        # on a full engine stop we do NOT flag entities unavailable.
        # The whole process is going away (often alongside HA); marking every
        # servent entity unavailable would be pointless churn and could race the
        # HA connection teardown. Auto-unavailable is for per-app death only.
        await self.__terminate_multiple_apps(
            list(self.__app_registrations.values()),
            remove_from_app_registry=True,
            mark_entities_unavailable=False,
        )

    def __build_terminate_apps_using_service_callback(
        self,
    ) -> Callable[[], Awaitable[None]]:
        async def app_termination_callback() -> None:
            apps_to_terminate = [
                registration
                for registration in self.__app_registrations.values()
                if registration.active_instance is not None
            ]

            _logcore.log(
                WARNING if len(apps_to_terminate) > 0 else DEBUG,
                "Terminating {apps_to_terminate} Apps",
                apps_to_terminate=len(apps_to_terminate),
            )

            app_terminations = [self.__terminate_app(app_name) for app_name in apps_to_terminate]
            await asyncio.gather(*app_terminations)

        return app_termination_callback

    def __build_start_apps_using_service_callback(
        self,
    ) -> Callable[[], Awaitable[None]]:
        async def app_start_callback() -> None:
            apps_to_start = [
                registration
                for registration in self.__app_registrations.values()
                if registration.active_instance is None
            ]

            _logcore.warning(
                "Starting {reload_app_count} Apps",
                reload_app_count=len(apps_to_start),
            )
            app_reloads = [self.__start_app(app_registration) for app_registration in apps_to_start]
            await asyncio.gather(*app_reloads)

        return app_start_callback

    async def __terminate_multiple_apps(
        self,
        app_names_to_terminate: list[AppRegistration],
        *,
        remove_from_app_registry: bool,
        mark_entities_unavailable: bool = True,
    ) -> None:
        if not app_names_to_terminate:
            _logcore.warning("Called termination on an empty app list")
            return

        # Terminate in parallel. __terminate_app takes the per-app lock, so
        # distinct apps run concurrently while each app stays serialized against
        # any racing start/reload.
        await asyncio.gather(
            *(
                self.__terminate_app(reg, mark_entities_unavailable=mark_entities_unavailable)
                for reg in app_names_to_terminate
            ),
        )

        if not remove_from_app_registry:
            return

        for app_registration in app_names_to_terminate:
            app_name_for_logs = app_registration.get_app_name_for_logs()
            _logcore.trace(
                "Removing app {app_name} from registrations",
                app_name=app_name_for_logs,
            )

            if app_registration.app_name in self.__app_registrations:
                self.__app_registrations.pop(app_registration.app_name)
            else:
                _logcore.warning(
                    "Tried to remove app {app_name} from registrations, but it was not found",
                    app_name=app_name_for_logs,
                )

            path_apps = self.__apps_by_path.get(app_registration.app_path)
            if path_apps is not None:
                path_apps.discard(app_registration)
                if not path_apps:
                    del self.__apps_by_path[app_registration.app_path]

    def get_stats(self) -> AppEngineStats:
        total_apps = len(self.__app_registrations.values())

        def _status_of(r: AppRegistration) -> AppStatus:
            if r.active_instance is not None:
                return r.active_instance.status
            # No live instance: a failed start attempt is FAILED (not TERMINATED)
            # so the failure stays visible to the health device / startup summary.
            return AppStatus.FAILED if r.failed else AppStatus.TERMINATED

        apps_per_status = {
            status: [r.app_name for r in self.__app_registrations.values() if _status_of(r) == status]
            for status in AppStatus
        }

        return AppEngineStats(
            total_apps=total_apps,
            apps_per_status=apps_per_status,
        )

    def get_uptime_seconds(self) -> float:
        """Return the engine uptime in seconds."""
        return time.time() - self.__startup_time

    def get_reload_count(self) -> int:
        """Return the current reload counter."""
        return self.__reload_counter

    def get_hass_core(self) -> HassCore | None:
        """Return the HassCore instance, or None if HA is not configured."""
        return self.__hass_core

    def get_running_apps_by_name(self) -> dict[str, AppBase[Any]]:
        """Return running app instances keyed by app name.

        Used by the attachable async console to expose ``apps`` in the REPL
        namespace. Only apps with a live instance are included.
        """
        return {
            name: registration.active_instance.app
            for name, registration in self.__app_registrations.items()
            if registration.active_instance is not None
        }

    def get_a_hass_plugin(self) -> HassPlugin | None:
        """Return one running app's HassPlugin, or None.

        The console exposes ``hass``/``entities``/``services`` with the same
        ergonomics apps have. A ``HassPlugin`` needs a wrapper + prepared
        callbacks, so rather than fabricate one we borrow a live app's plugin.
        Returns None when no app is running (the console then falls back to the
        raw ``HassCore``). HA being disabled is orthogonal — a borrowed plugin
        simply reports ``is_enabled() is False``.
        """
        for registration in self.__app_registrations.values():
            wrapper = registration.active_instance
            if wrapper is None:
                continue
            plugin = wrapper.get_plugin(HassPlugin, "hass")
            if plugin is not None:
                return plugin
        return None

    # ------------------------------------------------------------------
    # watchdog wiring + read surfaces
    # ------------------------------------------------------------------

    def __is_app_running(self, app_name: str) -> bool:
        """Return True if ``app_name`` is currently RUNNING (watchdog stability check)."""
        registration = self.__app_registrations.get(app_name)
        if registration is None or registration.active_instance is None:
            return False
        return registration.active_instance.status == AppStatus.RUNNING

    def __app_opted_out_of_watchdog(self, app_name: str) -> bool:
        """Return True if the app opted out of the watchdog (or is the health app).

        The internal ``domovoy_health`` app is always excluded — it is engine-owned
        and its own failure is surfaced separately, not auto-restarted on a loop.
        """
        if app_name == "domovoy_health":
            return True
        registration = self.__app_registrations.get(app_name)
        if registration is None:
            return False
        return not registration.watchdog

    async def __notify_watchdog_exhausted(self, app_name: str, error_summary: str | None) -> None:
        """Page via failure notifications when the watchdog exhausts its retries for an app."""
        registration = self.__app_registrations.get(app_name)
        app_name_for_logs = registration.get_app_name_for_logs() if registration is not None else app_name
        await self.__failure_notifier.notify_app_failed(
            hass_core=self.__hass_core,
            app_name=app_name,
            app_name_for_logs=app_name_for_logs,
            phase="watchdog",
            error_summary=error_summary,
        )

    def get_watchdog_history(self, limit: int | None = None) -> list[WatchdogRestartRecord]:
        """Return recent watchdog restart records, newest first."""
        return self.__watchdog.get_history(limit)

    def get_watchdog_state(self, app_name: str) -> WatchdogState | None:
        """Return the watchdog backoff state for an app, or None."""
        return self.__watchdog.get_state(app_name)

    def __get_engine_info(self) -> tuple[float, bool | None]:
        """Return (uptime_seconds, hass_connected) for the health check endpoint.

        Returns:
            Tuple of (uptime_s, hass_connected) where hass_connected is:
            - True if HA is configured and connected
            - False if HA is configured but disconnected
            - None if HA is not configured

        """
        uptime_s = self.get_uptime_seconds()
        hass_connected = None if self.__hass_core is None else self.__hass_core.is_connected()
        return uptime_s, hass_connected
