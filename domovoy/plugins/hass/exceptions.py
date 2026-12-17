from typing import Any

from domovoy.core.errors import DomovoyLogOnlyOnDebugWhenUncaughtError
from domovoy.plugins.hass.types import EntityID, PrimitiveHassValue


class HassError(Exception): ...


class HassApiAuthenticationError(HassError):
    def __init__(self) -> None:
        super().__init__(
            "Failed to authenticate to Home Assistant Websocket API. Please check your access_token",
        )


class HassApiParseError(HassError): ...


class HassApiConnectionError(HassError, DomovoyLogOnlyOnDebugWhenUncaughtError): ...


class HassApiConnectionResetError(HassApiConnectionError): ...


class HassApiInvalidValueError(HassError): ...


class HassUnknownEntityError(HassError):
    def __init__(self, entity_id: EntityID) -> None:
        super().__init__(f"Entity ID: {entity_id} was not found.")


class HassConfirmationError(HassError):
    """Raised by call_and_confirm when the entity never reached the expected state.

    Carries the last observed state and (if any) the last service-call error so
    callers can inspect what actually happened after retries were exhausted.
    """

    def __init__(
        self,
        *,
        entity_id: EntityID,
        expected_states: list[str],
        last_state: PrimitiveHassValue | None,
        attempts: int,
        last_error: Exception | None = None,
    ) -> None:
        super().__init__(
            f"Entity {entity_id} did not reach state(s) {expected_states} after "
            f"{attempts} attempt(s). Last observed state: {last_state!r}."
            + (f" Last service call error: {last_error}" if last_error is not None else ""),
        )
        self.entity_id = entity_id
        self.expected_states = expected_states
        self.last_state = last_state
        self.attempts = attempts
        self.last_error = last_error


class HassApiCommandError(HassError):
    command_id: int
    code: int
    message: str
    full_response: dict[str, Any]

    def __init__(
        self,
        *,
        command_id: int,
        code: int,
        message: str,
        full_response: dict[str, Any],
        original_command: dict[str, Any],
    ) -> None:
        message = full_response.get("message", message)
        super().__init__(
            "Received Error from HASS:"
            f"{message}. Code: {code}. Command ID: {command_id}. "
            f"Full response: {full_response}. Original Command: {original_command}",
        )

        self.message = message
        self.full_response = full_response
        self.command_id = command_id
        self.code = code


class HassHistoryError(HassError):
    """Raised when a recorder history or statistics command fails.

    Wraps the underlying ``HassApiCommandError`` and adds context about which
    entity ids / statistic ids were being queried so the app author can
    distinguish between a command error and a plain "no data" empty list.
    """

    def __init__(self, *, command: str, context: str, cause: Exception) -> None:
        super().__init__(
            f"HA recorder command '{command}' failed for {context}: {cause}",
        )
        self.command = command
        self.context = context
        self.__cause__ = cause
