from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field
from typing import Any, Literal, TextIO

import pytz
from astral import LocationInfo
from astral.location import Location
from pytz import BaseTzInfo
from serde import deserialize
from serde.yaml import from_yaml

from domovoy.core.errors import DomovoyError
from domovoy.core.services.secrets.secret_ref import SecretRef


def _has_token(value: object | None) -> bool:
    return isinstance(value, SecretRef) or bool(value)


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class AstralConfig:
    name: str
    region: str
    timezone: str
    latitude: float
    longitude: float


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class LoggingHandlerConfig:
    formatter: str | None = None
    formatter_with_app_name: str | None = None
    log_level: Literal["critical", "error", "warning", "info", "debug", "trace"] | None = None

    def get_numeric_log_level(self) -> int | None:  # noqa: PLR0911
        if self.log_level == "critical":
            return logging.CRITICAL

        if self.log_level == "error":
            return logging.ERROR

        if self.log_level == "warning":
            return logging.WARNING

        if self.log_level == "info":
            return logging.INFO

        if self.log_level == "debug":
            return logging.DEBUG

        if self.log_level == "trace":
            return logging.TRACE  # type: ignore

        return None


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)  # type: ignore
class StreamLoggingHandler(LoggingHandlerConfig):
    stream: Literal["stdout", "stderr"] = "stdout"

    def get_actual_output_stream(self) -> TextIO | None:
        if self.stream == "stdout":
            return sys.stdout

        if self.stream == "stderr":
            return sys.stderr

        return None


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)  # type: ignore
class FileLoggingHandler(LoggingHandlerConfig):
    filename: str  # type: ignore


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)  # type: ignore
class OpenObserveLoggingHandler(LoggingHandlerConfig):
    username: str  # type: ignore
    password: str  # type: ignore
    url: str  # type: ignore


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)  # type: ignore
class LoggingConfig(LoggingHandlerConfig):
    handlers: set[StreamLoggingHandler | FileLoggingHandler | OpenObserveLoggingHandler] = field(default_factory=set)

    def __add__(self, b: LoggingConfig) -> LoggingConfig:
        return LoggingConfig(
            handlers=self.handlers | b.handlers,
            formatter=b.formatter if b.formatter is not None else self.formatter,
            formatter_with_app_name=b.formatter_with_app_name
            if b.formatter_with_app_name is not None
            else self.formatter_with_app_name,
            log_level=b.log_level if b.log_level is not None else self.log_level,
        )


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class GraphQLConfig:
    enabled: bool = True
    auth_required: bool = True
    development_mode: bool = False
    enable_shutdown_mutation: bool = False
    max_depth: int = 8
    max_fields: int = 200
    max_aliases: int = 20

    def validate(self) -> None:
        if self.max_depth < 1:
            raise ValueError("webapi.graphql.max_depth must be >= 1")
        if self.max_fields < 1:
            raise ValueError("webapi.graphql.max_fields must be >= 1")
        if self.max_aliases < 0:
            raise ValueError("webapi.graphql.max_aliases must be >= 0")


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class WebhooksConfig:
    enabled: bool = True
    auth_required: bool = True
    auth_token: Any = None
    client_max_size: int = 1024 * 1024
    max_app_name_length: int = 128
    max_webhook_path_length: int = 512

    def validate(self) -> None:
        if self.client_max_size < 1:
            raise ValueError("webapi.webhooks.client_max_size must be >= 1")
        if self.max_app_name_length < 1:
            raise ValueError("webapi.webhooks.max_app_name_length must be >= 1")
        if self.max_webhook_path_length < 1:
            raise ValueError("webapi.webhooks.max_webhook_path_length must be >= 1")


_VALID_MCP_LOG_LEVELS = ("TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class McpConfig:
    enabled: bool = False
    auth_required: bool = True
    auth_token: Any = None
    # Instance name surfaced as the MCP `Server(name=...)` field. Most clients
    # render this in their UI and serverInfo. Lets agents distinguish multiple
    # Domovoy instances (e.g. dev vs prod, multiple homes) when listing servers.
    instance_name: str = "domovoy"
    # Progressive disclosure: when true (default), the tool list is gated behind
    # an `activate` tool. Agents must call `activate` once per session before the
    # other tools become discoverable via tools/list_changed. Disable for tests
    # or aggregator clients that flatten tool catalogs and would re-introduce noise.
    require_activation: bool = True
    # Gate the generic `fire_event` MCP tool. Off by default because it
    # is an unbounded escape hatch (it can drive any HA automation). Per-action
    # opt-in exposure (meta.expose_mcp_action) needs no flag; only this generic
    # tool does. When false the tool is neither advertised nor invokable.
    enable_fire_event: bool = False
    # `log_level` and `log_buffer_size` configure the SHARED RingBufferHandler that
    # both MCP `get_logs` and GraphQL `logs` read from. Named under `webapi.mcp.*`
    # because MCP is the primary consumer; documented in CLAUDE.md.
    log_level: str = "DEBUG"
    log_buffer_size: int = 5000

    def validate(self) -> None:
        if self.enabled and self.auth_required and not _has_token(self.auth_token):
            raise ValueError(
                "webapi.mcp.auth_token is required when webapi.mcp.enabled and webapi.mcp.auth_required are true",
            )
        if not self.instance_name:
            raise ValueError("webapi.mcp.instance_name must be a non-empty string")
        if self.log_level.upper() not in _VALID_MCP_LOG_LEVELS:
            msg = f"webapi.mcp.log_level must be one of {', '.join(_VALID_MCP_LOG_LEVELS)}; got {self.log_level!r}"
            raise ValueError(msg)
        if self.log_buffer_size < 1:
            msg = f"webapi.mcp.log_buffer_size must be >= 1, got {self.log_buffer_size}"
            raise ValueError(msg)


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class LogStreamConfig:
    """Live log streaming configuration.

    Controls the ``GET /logs/stream`` SSE endpoint that exposes the ring-buffer
    subscriber machinery to dashboard and CLI consumers.

    ``auth_required`` defaults to ``True`` and uses the shared ``webapi.auth_token``
    (or a dedicated ``auth_token`` override).  The token may be passed as an
    ``Authorization: Bearer`` header **or** a ``?token=`` query parameter — the
    latter exists for browser ``EventSource`` which cannot set custom headers.

    Slow clients are handled by a bounded ``asyncio.Queue`` (``subscriber_queue_size``
    entries).  When the queue is full, the oldest entry is evicted and a drop notice
    is emitted as an SSE ``event: dropped`` frame.  Defaults match the ring-buffer
    subscriber bounds used elsewhere.

    ``keepalive_interval`` seconds of inactivity causes a ``": keepalive"`` SSE
    comment to be sent so that proxies and browser EventSource implementations do
    not close the connection.
    """

    enabled: bool = False
    auth_required: bool = True
    auth_token: Any = None
    # Bounded subscriber queue — same guard as the ring buffer subscribers.
    subscriber_queue_size: int = 1000
    # Keepalive comment interval (seconds); set to 0 to disable.
    keepalive_interval: float = 15.0

    def validate(self) -> None:
        if self.subscriber_queue_size < 1:
            msg = f"webapi.log_stream.subscriber_queue_size must be >= 1, got {self.subscriber_queue_size}"
            raise ValueError(msg)
        if self.keepalive_interval < 0:
            msg = f"webapi.log_stream.keepalive_interval must be >= 0, got {self.keepalive_interval}"
            raise ValueError(msg)


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class DashboardConfig:
    """Built-in single-page web dashboard.

    Serves a restrained, no-build operational UI at ``/`` (root) plus the
    vendored htmx asset. The HTML page and static asset are served
    **unauthenticated** — they contain no data. All reads and mutating actions
    (per-app restart, reload, engine shutdown) flow through the existing
    authenticated GraphQL endpoint, so the security boundary stays exactly
    where it already is. There is deliberately no ``dashboard.auth_token``: the
    page acquires the GraphQL bearer token via a one-time ``?token=`` query
    param, stores it in ``localStorage``, strips it from the URL, and sends it
    on every GraphQL call.

    Disabled by default until the surface is stable; enabling it also requires
    the GraphQL endpoint (it is the dashboard's only data/action channel).
    """

    enabled: bool = False

    def validate(self) -> None:
        # No fields to validate; the enabled/GraphQL-dependency check lives on
        # WebApiConfig.validate() where both configs are visible.
        return


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class MetricsConfig:
    """Prometheus-style metrics endpoint.

    Serves an unauthenticated ``GET /metrics`` endpoint rendering app status,
    callback invocation and error counts, reload statistics, uptime, and HA
    connection state in Prometheus text format (RFC 1945).

    Disabled by default (Low priority for most single-home users where the health-device
    HA sensors + long-term statistics provide graphing). Metrics are intentionally
    unauthenticated (like ``/healthz``) for scraper convenience. Metric values
    contain no secrets.
    """

    enabled: bool = False

    def validate(self) -> None:
        # No fields to validate; metrics are simple counters with no config.
        return


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class WebApiConfig:
    port: int = 8081
    address: str = "127.0.0.1"
    auth_token: Any = None
    cors_allowed_origins: list[str] = field(default_factory=list)
    graphql: GraphQLConfig = field(default_factory=GraphQLConfig)
    webhooks: WebhooksConfig = field(default_factory=WebhooksConfig)
    mcp: McpConfig = field(default_factory=McpConfig)
    log_stream: LogStreamConfig = field(default_factory=LogStreamConfig)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    metrics: MetricsConfig = field(default_factory=MetricsConfig)

    @property
    def server_enabled(self) -> bool:
        return (
            self.graphql.enabled
            or self.webhooks.enabled
            or self.mcp.enabled
            or self.log_stream.enabled
            or self.dashboard.enabled
            or self.metrics.enabled
        )

    def validate(self) -> None:
        self.graphql.validate()
        self.webhooks.validate()
        self.mcp.validate()
        self.log_stream.validate()
        self.dashboard.validate()
        self.metrics.validate()

        # The dashboard's only data/action channel is GraphQL, so it
        # is useless (and its Restart/Reload/Shutdown buttons dead) without it.
        if self.dashboard.enabled and not self.graphql.enabled:
            msg = "webapi.dashboard.enabled requires webapi.graphql.enabled (the dashboard's only data channel)"
            raise ValueError(msg)

        if self.graphql.enabled and self.graphql.auth_required and not _has_token(self.auth_token):
            msg = "webapi.auth_token is required when webapi.graphql.auth_required is true"
            raise ValueError(msg)

        webhook_token = self.webhooks.auth_token or self.auth_token
        if self.webhooks.enabled and self.webhooks.auth_required and not _has_token(webhook_token):
            msg = (
                "webapi.webhooks.auth_token or webapi.auth_token is required when webapi.webhooks.auth_required is true"
            )
            raise ValueError(msg)

        log_stream_token = self.log_stream.auth_token or self.auth_token
        if self.log_stream.enabled and self.log_stream.auth_required and not _has_token(log_stream_token):
            msg = (
                "webapi.log_stream.auth_token or webapi.auth_token is required "
                "when webapi.log_stream.auth_required is true"
            )
            raise ValueError(msg)


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class CallbackHistoryConfig:
    """Bounded per-callback invocation history.

    Controls the "why did/didn't this callback fire?" ring buffers that
    ``AppWrapper`` maintains on the callback hot path. Defaults are conservative
    because this instruments every callback in the system.
    """

    # Master switch. When false, no records are captured and the hot path stays
    # at its pre-history cost.
    enabled: bool = True
    # Records retained per callback (deque maxlen).
    per_callback_size: int = 20
    # Whether to capture trigger args/kwargs at all. When false, records still
    # carry timestamp/duration/outcome/exception but no payload — the safe
    # choice when payloads may contain sensitive data.
    capture_payload: bool = True
    # Per-record ceiling for the trigger summary + payload repr (characters).
    payload_max_chars: int = 1024
    # Per-record ceiling for the retained traceback tail (characters).
    traceback_tail_max_chars: int = 2048
    # Engine-wide memory guard: total number of records across ALL callbacks.
    # When exceeded, the oldest callbacks' histories are trimmed. 0 disables the
    # cap (per-callback bounds still apply).
    max_total_records: int = 10000

    def validate(self) -> None:
        if self.per_callback_size < 1:
            raise ValueError("callback_history.per_callback_size must be >= 1")
        if self.payload_max_chars < 0:
            raise ValueError("callback_history.payload_max_chars must be >= 0")
        if self.traceback_tail_max_chars < 0:
            raise ValueError("callback_history.traceback_tail_max_chars must be >= 0")
        if self.max_total_records < 0:
            raise ValueError("callback_history.max_total_records must be >= 0")


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class ReloadHistoryConfig:
    """Bounded hot-reload event history.

    Controls the in-memory ring of ``ReloadEvent`` records that answers "did my
    last save take, and are my apps healthy?" and drives the reload-regression
    notification.
    """

    # Number of reload events to retain in memory (deque maxlen).
    history_size: int = 50
    # Per-record cap for the captured first-error line (characters).
    error_line_max_chars: int = 2048
    # When true, emit a WARNING-level notification when a reload regresses an app
    # (it was RUNNING before the reload and FAILED after). Failure notifications mirror
    # this to an HA persistent notification / servent sensor.
    notify_on_regression: bool = True

    def validate(self) -> None:
        if self.history_size < 1:
            raise ValueError("reload_history.history_size must be >= 1")
        if self.error_line_max_chars < 0:
            raise ValueError("reload_history.error_line_max_chars must be >= 0")


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class ErrorDigestConfig:
    """Daily error digest configuration.

    When enabled, the engine sends a daily summary of grouped ERROR+ messages
    via the notification channels defined in the parent FailureNotificationsConfig.

    Configuration:
    - ``enabled: false`` — opt-in; disabled by default (no digest).
    - ``time: "09:00"`` — time of day to send digest (HH:MM format, UTC).
    - ``min_level: "ERROR"`` — minimum log level (ERROR, WARNING, CRITICAL).
    - ``lookback_hours: 24`` — how far back to scan for errors.
    """

    enabled: bool = False
    time: str = "09:00"  # UTC HH:MM
    min_level: str = "ERROR"  # ERROR, WARNING, CRITICAL
    lookback_hours: int = 24

    def validate(self) -> None:
        # Validate time format HH:MM
        def _validate_time() -> None:
            parts = self.time.split(":")
            if len(parts) != 2:
                msg = f"error_digest.time {self.time!r} must be HH:MM format (UTC): invalid format"
                raise ValueError(msg)
            try:
                hour = int(parts[0])
                minute = int(parts[1])
            except ValueError as e:
                msg = f"error_digest.time {self.time!r} must be HH:MM format (UTC): {e}"
                raise ValueError(msg) from e
            if not (0 <= hour < 24 and 0 <= minute < 60):
                msg = f"error_digest.time {self.time!r} hour/minute out of range"
                raise ValueError(msg)

        _validate_time()

        # Validate min_level
        valid_levels = {"TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if self.min_level not in valid_levels:
            msg = f"error_digest.min_level must be one of {valid_levels}"
            raise ValueError(msg)

        # Validate lookback_hours
        if self.lookback_hours < 1:
            raise ValueError("error_digest.lookback_hours must be >= 1")


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class FailureNotificationsConfig:
    """App-failure notifications and daily error digest.

    When an app enters FAILED status (at startup, after reload, or from a
    crashed initialize()), the engine pushes a notification into HA.  All
    delivery is HA-down-tolerant: failures are logged and swallowed, never
    propagated to callers.

    Defaults:
    - ``on_app_failed: true`` — push on every FAILED transition (when HA enabled).
    - ``persistent_notification: true`` — always create a HA persistent_notification.
    - ``notify_service: null`` — no mobile push by default; set to e.g.
      ``notify.mobile_app_pixel`` to enable.
    - ``throttle: "15m"`` — suppress repeated notifications for the same
      (app, phase) pair within 15 minutes to prevent reload-loop spam.
    - ``aggregation_window: "2s"`` — wait for a short quiet period, then send
      one bounded summary for the whole failure burst.

    See ``ErrorDigestConfig`` for daily error digest options.
    """

    # Master enable/disable switch.
    on_app_failed: bool = True
    # Create a HA persistent_notification on failure.
    persistent_notification: bool = True
    # Optional mobile-push or other HA notify service ("domain.service").
    notify_service: str | None = None
    # Per-(app, phase) throttle window. Accepts any string parseable by
    # ``Interval.parse`` (e.g. "15m", "1h", "90s"). Defaults to 15 minutes.
    throttle: str = "15m"
    # Quiet window used to aggregate notification-eligible failures into one
    # persistent/mobile notification.
    aggregation_window: str = "2s"
    # Daily error digest configuration.
    error_digest: ErrorDigestConfig | None = None

    def validate(self) -> None:
        from domovoy.applications.types import Interval  # noqa: PLC0415

        try:
            Interval.parse(self.throttle)
        except (ValueError, AttributeError) as e:
            msg = f"notifications.throttle {self.throttle!r} is not a valid interval string: {e}"
            raise ValueError(msg) from e

        try:
            Interval.parse(self.aggregation_window)
        except (ValueError, AttributeError) as e:
            msg = f"notifications.aggregation_window {self.aggregation_window!r} is not a valid interval string: {e}"
            raise ValueError(msg) from e

        if self.error_digest:
            self.error_digest.validate()


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class HealthDeviceConfig:
    """Built-in Domovoy Health device in Home Assistant.

    When enabled (the default when HA is configured), the engine registers an
    internal ``DomovoyHealthApp`` that creates a "Domovoy Health" ServEnts
    device exposing engine-state sensors in Home Assistant.

    Configuration reference:

    .. code-block:: yaml

       health_device:
         enabled: true           # default; false skips the device entirely
         device_name: Domovoy    # display name in HA
         update_interval_seconds: 60  # periodic refresh cadence
    """

    enabled: bool = True
    device_name: str = "Domovoy"
    update_interval_seconds: int = 60

    def validate(self) -> None:
        if self.update_interval_seconds < 1:
            raise ValueError("health_device.update_interval_seconds must be >= 1")


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class WatchdogConfig:
    """Watchdog — auto-restart FAILED apps with backoff.

    When an app enters FAILED status the engine hands it to a supervisor that
    retries with exponential backoff and a max-attempts cap. Transient startup
    failures (a cloud API timeout, an HA boot race, a flaky device) recover on
    their own; a persistent failure exhausts its retries, is left FAILED, and
    pages the user once via failure notifications.

    Disabled by default: auto-restart can mask a real bug (an app that fails
    every time just churns), so it must be opted into.

    Configuration reference:

    .. code-block:: yaml

       watchdog:
         enabled: false           # default; true turns on auto-restart
         max_retries: 5           # attempts before giving up
         backoff_schedule: [30, 120, 600, 3600]  # seconds per attempt (last repeats)
         stability_window_seconds: 30  # RUNNING must hold this long to reset backoff
         history_size: 100        # recent restart records kept in memory
    """

    enabled: bool = False
    max_retries: int = 5
    # Backoff seconds per attempt. The last value repeats once attempts exceed
    # the schedule length (acts as the cap). Empty falls back to the module
    # default 30s -> 2m -> 10m -> 1h.
    backoff_schedule: list[float] = field(default_factory=lambda: [30.0, 120.0, 600.0, 3600.0])
    # An app must stay RUNNING this long after a watchdog restart before its
    # backoff resets. Guards against a crash-loop draining the retry budget by
    # flapping RUNNING for a moment.
    stability_window_seconds: float = 30.0
    # Recent watchdog restart records retained in memory (ring buffer).
    history_size: int = 100

    def validate(self) -> None:
        if self.max_retries < 0:
            raise ValueError("watchdog.max_retries must be >= 0")
        if any(s < 0 for s in self.backoff_schedule):
            raise ValueError("watchdog.backoff_schedule values must all be >= 0")
        if self.stability_window_seconds < 0:
            raise ValueError("watchdog.stability_window_seconds must be >= 0")
        if self.history_size < 1:
            raise ValueError("watchdog.history_size must be >= 1")


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class LoopMonitorConfig:
    """Detect app code that blocks the shared event loop.

    Every app runs on one asyncio event loop, so a synchronous call (a blocking
    socket connect, ``time.sleep``, ``requests.get``) in one app stalls every
    other app's callbacks for as long as it runs. A watcher thread samples the
    loop thread's stack whenever the loop stops responding for longer than
    ``threshold_seconds``, attributes the stall to the app whose code was
    running, and reports it once the loop recovers: an ERROR in that app's log
    and, when ``notify`` is on, a throttled Home Assistant notification through
    the ``notifications`` channels.

    Configuration reference:

    .. code-block:: yaml

       loop_monitor:
         enabled: true            # default
         threshold_seconds: 0.5   # report stalls at least this long
         notify: true             # HA notification for app-attributed stalls
    """

    enabled: bool = True
    threshold_seconds: float = 0.5
    notify: bool = True

    def validate(self) -> None:
        if self.threshold_seconds <= 0:
            raise ValueError("loop_monitor.threshold_seconds must be > 0")


# Default UNIX-socket path for the attachable async console.
# Follows the runtime-site convention so a hardened container gets a writable
# path out of the box; local development can point it elsewhere.
_SHELL_SOCKET_DEFAULT = "/var/lib/domovoy/domovoy-shell.sock"


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class ShellConfig:
    """Attachable async console (``domovoy shell``).

    When enabled, the engine listens on a **UNIX domain socket** (never TCP)
    and serves an in-process Python REPL that evaluates in the engine's own
    event loop with a curated namespace (``engine``, ``apps``, ``hass``,
    ``entities``, ``services``, and helpers).

    Security model — why a filesystem socket is the whole boundary:

    - The REPL is *arbitrary code execution* inside the running engine. There is
      no sandbox and none is attempted; the goal is a developer debug console,
      not a multi-tenant service.
    - The socket is created with mode ``0600`` (owner read/write only). On a
      UNIX system the OS enforces that only the process owner (and root) may
      ``connect()`` to it. That filesystem permission **is** the authentication:
      anyone who can open the socket already has the privileges of the user
      running Domovoy and could attach a debugger or edit app files anyway. A
      bearer token would add no real boundary while implying a false one, so
      none is used. This is exactly why TCP is refused — a TCP listener has no
      such owner-scoped guarantee and would expose code execution to the
      network.
    - Disabled by default. It must be explicitly opted into per deployment.

    Concurrency note: statements execute on the engine's event loop, so a
    long-running or blocking statement stalls the engine (callbacks, scheduling,
    HA I/O) until it returns. This is acceptable for a manual debug tool but is
    documented here and surfaced in the client banner.
    """

    enabled: bool = False
    # UNIX socket path the server binds and the client connects to. Both sides
    # read this from config so they agree without extra flags.
    socket_path: str = _SHELL_SOCKET_DEFAULT

    def validate(self) -> None:
        if not self.socket_path:
            raise ValueError("shell.socket_path must be a non-empty string")


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class SecretsConfig:
    file: str
    vault_password_file: str | None = None


# ---------------------------------------------------------------------------
# Notify channels config
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# LLM helper plugin config
# ---------------------------------------------------------------------------


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class LlmConfig:
    """Engine-level LLM provider configuration.

    Controls which LLM provider backs ``self.llm.complete()`` and
    ``self.llm.extract()``.  Three providers are supported:

    - ``anthropic`` — Anthropic Messages API (requires ``api_key``).
    - ``openai`` — OpenAI Chat Completions API (requires ``api_key``).
    - ``ollama`` — Ollama OpenAI-compatible API (no key; configure ``base_url``).

    ``api_key`` accepts a plain string **or** the mapping form
    ``{secret: <vault-key>}``, which is coerced into a
    :class:`~domovoy.core.services.secrets.secret_ref.SecretRef` resolved lazily
    at call time — so vault hot-reload rotates credentials without a restart.

    Example ``config.yml`` fragment::

        llm:
          provider: anthropic
          model: claude-haiku-4-5
          api_key: { secret: anthropic_api_key }

        # Ollama (local, no auth)
        llm:
          provider: ollama
          model: llama3.2
          base_url: http://localhost:11434
    """

    provider: str
    model: str
    # api_key may be a plain string or the mapping form {secret: <vault-key>}.
    # Typed as Any so pyserde does not attempt to coerce the dict form; the
    # LlmCore constructor converts it to a SecretRef via _coerce_llm_secret().
    api_key: Any = None
    base_url: str | None = None

    def validate(self) -> None:
        _valid_providers = ("anthropic", "openai", "ollama")
        if self.provider not in _valid_providers:
            msg = f"llm.provider={self.provider!r} is not valid; must be one of {', '.join(_valid_providers)}"
            raise ValueError(msg)
        if self.provider in ("anthropic", "openai") and not self.api_key:
            msg = f"llm.api_key is required for the {self.provider} provider"
            raise ValueError(msg)


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class NotifyConfig:
    """Engine-level notification channel configuration.

    Defines named channels (each with a provider type and credentials) and an
    optional default channel.  ``self.notify.send(...)`` delivers to the
    default channel when no ``channel=`` argument is supplied.

    Channel entries are free-form mappings validated per provider type at
    engine startup (see ``NotifyCore``).  Secret-bearing fields (``token``,
    ``bot_token``, ``user_key``, ``api_token``, and both ``url`` and ``token``
    of a ``event_webhook`` channel) accept either a plain string
    or the mapping form ``{secret: <vault-key>}``, which is coerced into a
    :class:`SecretRef` resolved lazily at send time — so vault hot-reload
    rotates provider credentials without a restart.

    Example ``config.yml`` fragment::

        notify:
          default: phone
          channels:
            phone:
              type: ntfy
              url: https://ntfy.sh
              topic: my-secret-topic
              token: { secret: ntfy_token }
            alerts:
              type: telegram
              bot_token: { secret: telegram_bot_token }
              chat_id: 123456789
            emergencies:
              type: pushover
              user_key: { secret: pushover_user }
              api_token: { secret: pushover_token }
            event_webhook:
              type: event_webhook
              url: { secret: event_webhook_url }
              token: { secret: event_webhook_token }
    """

    default: str | None = None
    channels: dict[str, Any] = field(default_factory=dict)
    # Optional quiet-hours window suppressing non-urgent sends.
    # ``{start: "HH:MM", end: "HH:MM"}`` (end exclusive; may wrap midnight).
    quiet_hours: dict[str, Any] | None = None

    def validate(self) -> None:
        if self.default is not None and self.default not in self.channels:
            msg = (
                f"notify.default={self.default!r} does not match any channel in notify.channels "
                f"({', '.join(sorted(self.channels))})"
            )
            raise ValueError(msg)
        _valid_types = ("ntfy", "telegram", "pushover", "event_webhook")
        for name, cfg in self.channels.items():
            provider_type = cfg.get("type") if isinstance(cfg, dict) else None
            if provider_type not in _valid_types:
                msg = (
                    f"notify.channels.{name}.type={provider_type!r} is not valid; "
                    f"must be one of {', '.join(_valid_types)}"
                )
                raise ValueError(msg)
        if self.quiet_hours is not None:
            for key in ("start", "end"):
                if key not in self.quiet_hours:
                    msg = f"notify.quiet_hours is missing required key {key!r} (need both start and end)"
                    raise ValueError(msg)


# ---------------------------------------------------------------------------
# MQTT broker config
# ---------------------------------------------------------------------------


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class MqttConfig:
    """Engine-level MQTT broker configuration.

    Entirely optional — when no ``mqtt:`` block is present, the engine never
    opens a broker connection and any ``self.mqtt`` usage raises
    :class:`~domovoy.core.errors.DomovoyMqttNotEnabledError` (mirroring the
    hass-not-configured pattern).

    ``username`` / ``password`` accept a plain string **or** the mapping form
    ``{secret: <vault-key>}``, which is coerced into a
    :class:`~domovoy.core.services.secrets.secret_ref.SecretRef` resolved
    lazily at (re)connect time — so vault hot-reload rotates broker
    credentials on the next reconnect without editing config.

    Example ``config.yml`` fragment::

        mqtt:
          host: 10.0.0.5
          port: 1883                        # default
          username: domovoy                 # optional
          password: { secret: mqtt_password }  # optional; plain string also works
          client_id: domovoy                # default
          keepalive: 60                     # seconds; default
          tls: false                        # default; true enables TLS
          # tls_ca_cert: /path/to/ca.crt    # optional custom CA bundle
          # tls_insecure: false             # skip hostname/cert verification (testing only)
          reconnect_min_seconds: 1.0        # first-retry backoff
          reconnect_max_seconds: 60.0       # backoff cap
    """

    host: str
    port: int = 1883
    # username/password may be a plain string or the mapping form
    # {secret: <vault-key>}. Typed as Any so pyserde does not coerce the dict
    # form; MqttCore converts them via _coerce_mqtt_secret().
    username: Any = None
    password: Any = None
    client_id: str = "domovoy"
    keepalive: int = 60
    tls: bool = False
    tls_ca_cert: str | None = None
    tls_insecure: bool = False
    # Reconnect backoff: exponential from min to max (doubling), reset on a
    # successful connection.
    reconnect_min_seconds: float = 1.0
    reconnect_max_seconds: float = 60.0

    def validate(self) -> None:
        if not self.host:
            raise ValueError("mqtt.host must be a non-empty string")
        if not (1 <= self.port <= 65535):
            msg = f"mqtt.port must be between 1 and 65535, got {self.port}"
            raise ValueError(msg)
        if self.keepalive < 1:
            raise ValueError("mqtt.keepalive must be >= 1")
        if self.reconnect_min_seconds <= 0:
            raise ValueError("mqtt.reconnect_min_seconds must be > 0")
        if self.reconnect_max_seconds < self.reconnect_min_seconds:
            raise ValueError("mqtt.reconnect_max_seconds must be >= mqtt.reconnect_min_seconds")
        if not self.client_id:
            raise ValueError("mqtt.client_id must be a non-empty string")


# Default location for the engine-owned storage database. Mirrors the
# runtime-site convention (/var/lib/domovoy/...) so a Docker deployment gets a
# durable path out of the box; local development can point it elsewhere.
_STORAGE_DB_DEFAULT = "/var/lib/domovoy/domovoy.db"


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class StorageConfig:
    """Engine-owned persistent storage.

    One SQLite database file per deployment backs ``self.storage`` for every app
    (per-app namespacing keeps them isolated). ``database_path`` is the only knob;
    the default follows the runtime-site convention.
    """

    database_path: str = _STORAGE_DB_DEFAULT

    def validate(self) -> None:
        if not self.database_path:
            raise ValueError("storage.database_path must be a non-empty string")


@deserialize
@dataclass(kw_only=True, eq=True, frozen=True)
class HistoryPersistenceConfig:
    """Optional durable run/log history in the storage DB.

    Opt-in (``enabled: false`` by default) to keep the zero-footprint default —
    when disabled, no history rows are ever written and the engine behaves
    exactly as before. When enabled, callback invocations, reload events,
    watchdog restarts, and WARNING+ log entries are appended (write-behind) to
    the engine-owned SQLite database created by :class:`StorageCore` — no second
    database file is opened.

    Persistence is only active when BOTH ``enabled`` is true and the storage
    service is available (it always is by default; ``storage.database_path``
    controls where). Every SQLite error is logged and dropped so instrumentation,
    reloads, and queries never crash — queries fall back to memory-only.

    Retention is enforced periodically (piggy-backed on the flush cycle) by BOTH
    age (``retention_days``) and row count (``max_rows_*``); whichever prunes more
    wins. The in-memory ring-buffer queries (GraphQL ``logs`` / MCP ``get_logs``
    and ``get_callback_history``) fall through to this store when the requested
    ``since`` predates what the ring buffer still holds.
    """

    # Master switch. Off by default — zero-footprint default per the sketch.
    enabled: bool = False
    # Write-behind flush cadence (seconds). The hot path only enqueues; a
    # background task drains the queue into SQLite this often. Retention pruning
    # piggy-backs on the same cycle.
    flush_interval_seconds: float = 5.0
    # Maximum queued records held in memory before a flush. When exceeded, the
    # oldest queued records are dropped (with a WARNING) so a stalled/slow
    # executor can never grow memory without bound. This bounds the write-behind
    # queue, NOT what is retained on disk.
    max_queue_size: int = 20000
    # Retention by age: rows older than this many days are pruned each cycle.
    # 0 disables age-based pruning.
    retention_days: int = 30
    # Retention by count: max rows retained per table. When exceeded, the oldest
    # rows are pruned. 0 disables count-based pruning for that table.
    max_rows_callback_invocations: int = 100000
    max_rows_reload_events: int = 5000
    max_rows_watchdog_restarts: int = 5000
    max_rows_logs: int = 200000
    # Minimum log level persisted. Defaults to WARNING ("WARNING+
    # logs"). Records below this level are never enqueued.
    log_min_level: str = "WARNING"

    def validate(self) -> None:
        if self.flush_interval_seconds <= 0:
            raise ValueError("history_persistence.flush_interval_seconds must be > 0")
        if self.max_queue_size < 1:
            raise ValueError("history_persistence.max_queue_size must be >= 1")
        if self.retention_days < 0:
            raise ValueError("history_persistence.retention_days must be >= 0")
        for field_name in (
            "max_rows_callback_invocations",
            "max_rows_reload_events",
            "max_rows_watchdog_restarts",
            "max_rows_logs",
        ):
            if getattr(self, field_name) < 0:
                msg = f"history_persistence.{field_name} must be >= 0"
                raise ValueError(msg)
        # Validate the log level name eagerly so a typo fails config load, not
        # first flush. Import locally to avoid a module-level cycle.
        from domovoy.core.logging import parse_log_level  # noqa: PLC0415

        try:
            parse_log_level(self.log_min_level)
        except (KeyError, ValueError) as e:
            msg = f"history_persistence.log_min_level is not a valid level: {self.log_min_level!r}"
            raise ValueError(msg) from e


@deserialize(kw_only=True, frozen=True)
class MainConfig:
    app_suffix: str
    timezone: str
    app_path: str
    install_pip_dependencies: bool
    hass_access_token: str | None = None
    hass_url: str | None = None
    astral: AstralConfig | None = None

    logs: dict[str, LoggingConfig] = field(default_factory=dict)
    secrets: SecretsConfig | None = None
    webapi: WebApiConfig = field(default_factory=WebApiConfig)
    callback_history: CallbackHistoryConfig = field(default_factory=CallbackHistoryConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    history_persistence: HistoryPersistenceConfig = field(default_factory=HistoryPersistenceConfig)
    reload_history: ReloadHistoryConfig = field(default_factory=ReloadHistoryConfig)
    notifications: FailureNotificationsConfig = field(default_factory=FailureNotificationsConfig)
    health_device: HealthDeviceConfig = field(default_factory=HealthDeviceConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    llm: LlmConfig | None = None
    # Optional MQTT broker connection. None means "MQTT disabled";
    # self.mqtt raises DomovoyMqttNotEnabledError in that case.
    mqtt: MqttConfig | None = None
    watchdog: WatchdogConfig = field(default_factory=WatchdogConfig)
    shell: ShellConfig = field(default_factory=ShellConfig)
    loop_monitor: LoopMonitorConfig = field(default_factory=LoopMonitorConfig)
    # Dry-run mode. Can be set in config.yml or overridden by the
    # --dry-run CLI flag. When True, write operations are logged-and-skipped;
    # reads and subscriptions are real.
    dry_run: bool = False

    @property
    def hass_enabled(self) -> bool:
        return self.hass_url is not None and self.hass_access_token is not None

    def get_timezone(self) -> BaseTzInfo:
        # Cache the result so pytz.timezone() is not reconstructed on
        # every callback invocation (a hot path). Delegate to the module-level
        # cache since MainConfig is frozen.
        return _get_cached_timezone(self.timezone)

    def get_astral_location(self) -> Location | None:
        if self.astral is None:
            return None

        return Location(
            LocationInfo(
                self.astral.name,
                self.astral.region,
                self.astral.timezone,
                self.astral.latitude,
                self.astral.longitude,
            ),
        )


# Module-level cache so pytz.timezone() is only called once per
# timezone string rather than on every callback invocation.
_timezone_cache: dict[str, BaseTzInfo] = {}


def _get_cached_timezone(timezone_name: str) -> BaseTzInfo:
    if timezone_name not in _timezone_cache:
        _timezone_cache[timezone_name] = pytz.timezone(timezone_name)
    return _timezone_cache[timezone_name]


def load_main_config_from_yaml(config: str, source: str) -> None:
    import yaml  # noqa: PLC0415, I001

    from domovoy.core.config_errors import (  # noqa: PLC0415
        check_unknown_keys,
        render_config_serde_error,
        render_config_yaml_error,
    )
    from domovoy.core.logging import get_logger  # noqa: PLC0415
    from serde.compat import SerdeError  # noqa: PLC0415

    get_logger(__name__).info(
        "Loading Configuration for Domovoy from: {source}",
        source=source,
    )

    # --- YAML syntax errors ---
    try:
        yaml.safe_load(config)
    except yaml.YAMLError as exc:
        raise render_config_yaml_error(exc, source, config) from exc

    # --- Unknown key scan (pyserde silently ignores unknown keys, so we must
    #     catch them independently before deserialization) ---
    unknown_key_error = check_unknown_keys(config, source, MainConfig)
    if unknown_key_error is not None:
        raise unknown_key_error

    # --- Deserialization / type errors ---
    try:
        main_config = from_yaml(MainConfig, config)
    except SerdeError as exc:
        raise render_config_serde_error(exc, source, config) from exc
    except Exception as exc:
        # Catch-all for unexpected deserialization errors (e.g. beartype)
        raise render_config_serde_error(exc, source, config) from exc

    if isinstance(main_config, MainConfig):
        pass
    elif isinstance(main_config, list) and len(main_config) == 1:
        main_config = main_config[0]
    else:
        # Raise instead of logging-and-returning; starting with an
        # invalid config causes a confusing "Main configuration has not been
        # set" error far from the real cause.
        msg = (
            f"Configuration file at {source!r} is not valid: expected a single "
            f"MainConfig document, got {type(main_config).__name__!r}"
        )
        raise DomovoyError(msg)

    # Validate the timezone string eagerly at startup so an invalid
    # value fails here with a clear error rather than on the first callback.
    try:
        _get_cached_timezone(main_config.timezone)
    except Exception as e:
        msg = f"Invalid timezone {main_config.timezone!r} in configuration: {e}"
        raise DomovoyError(msg) from e

    # Fail fast on bad callback-history bounds rather than on the
    # first callback invocation.
    try:
        main_config.callback_history.validate()
    except ValueError as e:
        raise DomovoyError(str(e)) from e

    # Fail fast on an invalid storage path.
    try:
        main_config.storage.validate()
    except ValueError as e:
        raise DomovoyError(str(e)) from e

    # Fail fast on bad history-persistence bounds / log level.
    try:
        main_config.history_persistence.validate()
    except ValueError as e:
        raise DomovoyError(str(e)) from e

    # Fail fast on bad reload-history bounds.
    try:
        main_config.reload_history.validate()
    except ValueError as e:
        raise DomovoyError(str(e)) from e

    # Fail fast on a bad notifications throttle string.
    try:
        main_config.notifications.validate()
    except ValueError as e:
        raise DomovoyError(str(e)) from e

    # Fail fast on a bad health-device interval.
    try:
        main_config.health_device.validate()
    except ValueError as e:
        raise DomovoyError(str(e)) from e

    # Fail fast on bad notify channel config.
    try:
        main_config.notify.validate()
    except ValueError as e:
        raise DomovoyError(str(e)) from e

    # Fail fast on bad watchdog bounds.
    try:
        main_config.watchdog.validate()
    except ValueError as e:
        raise DomovoyError(str(e)) from e

    # Fail fast on a non-positive loop-monitor threshold.
    try:
        main_config.loop_monitor.validate()
    except ValueError as e:
        raise DomovoyError(str(e)) from e

    # Fail fast on an empty shell socket path.
    try:
        main_config.shell.validate()
    except ValueError as e:
        raise DomovoyError(str(e)) from e

    # Fail fast on a bad MQTT broker config.
    if main_config.mqtt is not None:
        try:
            main_config.mqtt.validate()
        except ValueError as e:
            raise DomovoyError(str(e)) from e

    # Fail fast on a bad LLM provider / missing api_key.
    if main_config.llm is not None:
        try:
            main_config.llm.validate()
        except ValueError as e:
            raise DomovoyError(str(e)) from e

    set_main_config(main_config)


_main_config = None


def set_main_config(config: MainConfig) -> None:
    global _main_config
    from domovoy.core.logging import get_logger  # noqa: PLC0415

    if _main_config is not None:
        e = DomovoyError(
            "Main Config is already set. It cannot be set to a new value",
        )
        get_logger(__name__).exception(e)
        raise e

    _main_config = config


def _override_main_config(config: MainConfig) -> None:
    """Replace the stored config without the guard.

    Only use this from the CLI entry point (``_handle_run``) to apply the
    ``--dry-run`` flag after ``load_main_config_from_yaml`` has already set the
    config.  This must never be called from app or engine code.
    """
    global _main_config
    _main_config = config


def get_main_config() -> MainConfig:
    if _main_config is None:
        raise DomovoyError("Main configuration has not been set")

    return _main_config
