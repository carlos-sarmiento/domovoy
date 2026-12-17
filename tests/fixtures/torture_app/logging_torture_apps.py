"""App that emits one identifiable log entry at every supported level.

Used by `scripts/mcp_logs_parity_test.py` to validate that MCP `get_logs`
returns the same content that ends up on disk via the FileLoggingHandler.
Each marker uses a unique prefix so the validator can grep for it precisely
in both the file and the MCP response.
"""

from dataclasses import dataclass

from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app


@dataclass(kw_only=True)
class LoggingTortureConfig(AppConfigBase): ...


class LoggingTortureApp(AppBase[LoggingTortureConfig]):
    async def initialize(self) -> None:
        # One simple message per level, in ascending severity.
        self.log.trace("LOGTORTURE-TRACE-MARKER simple message")
        self.log.debug("LOGTORTURE-DEBUG-MARKER simple message")
        self.log.info("LOGTORTURE-INFO-MARKER simple message")
        self.log.warning("LOGTORTURE-WARNING-MARKER simple message")
        self.log.error("LOGTORTURE-ERROR-MARKER simple message")
        self.log.critical("LOGTORTURE-CRITICAL-MARKER simple message")

        # Format-string variants (project uses {name}-style placeholders).
        self.log.info(
            "LOGTORTURE-INFO-FORMAT user={user} count={count}",
            user="alice",
            count=42,
        )

        # Multi-line message — verifies newlines round-trip through the buffer.
        self.log.warning("LOGTORTURE-WARNING-MULTI line1\nline2\nline3")

        # Final marker so the validator knows the app finished emitting.
        self.log.info("LOGTORTURE-DONE all levels emitted")


register_app(
    app_class=LoggingTortureApp,
    app_name="logging_torture",
    config=LoggingTortureConfig(),
)
