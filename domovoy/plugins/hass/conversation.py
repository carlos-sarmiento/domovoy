"""Typed dataclasses for HA Assist conversation support.

These are thin parse-once wrappers around the HA WebSocket response for:
  - ``conversation/process``   → :class:`ConversationResult`

The ``conversation/process`` command sends text to HA's Assist pipeline
(or a custom conversation agent) and returns the response intent, response text,
and conversation ID for follow-ups.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal


def _extract_speech_text(data: dict[str, Any]) -> str:
    """Pull the plain-text speech string from a conversation/process response.

    Real HA sends ``response.speech.plain`` as a **dict**
    (``{"speech": "<text>", "extra_data": ...}``), so the text lives at
    ``speech.plain.speech``. Older/simplified payloads (and some test fixtures)
    put the string directly at ``speech.plain``; both shapes are tolerated.
    """
    response = data.get("response", {})
    speech = response.get("speech", {}) if isinstance(response, dict) else {}
    plain = speech.get("plain", "") if isinstance(speech, dict) else ""
    if isinstance(plain, dict):
        return str(plain.get("speech", ""))
    return str(plain)


@dataclass(frozen=True)
class ConversationResult:
    """Result from a ``conversation/process`` command.

    Attributes:
        response_type:    One of ``'intent_error'``, ``'error'``, ``'intent'``, ``'action_done'``.
        response_text:    The assistant's response text (may be empty on error).
        intent:           Detected intent name if response_type is ``'intent'`` (e.g., ``'light.turn_on'``).
        intent_error:     Error text if response_type is ``'intent_error'``.
        conversation_id:  The conversation ID (UUID string); used for multi-turn follow-ups.

    Examples:
        Basic turn-on request:

        >>> result = await self.hass.converse("turn on the hallway light")
        >>> assert result.response_type in ("intent", "action_done")
        >>> print(result.response_text)

        Follow-up in same conversation:

        >>> result2 = await self.hass.converse("turn brighter", conversation_id=result.conversation_id)

    """

    response_type: Literal["intent_error", "error", "intent", "action_done"]
    response_text: str
    conversation_id: str
    intent: str | None = None
    intent_error: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConversationResult:
        """Parse a response dict from a ``conversation/process`` WS command."""
        response_type_raw = str(data.get("response", {}).get("response_type", "error"))
        # Validate against the Literal type
        if response_type_raw not in ("intent_error", "error", "intent", "action_done"):
            response_type_raw = "error"

        return cls(
            response_type=response_type_raw,  # type: ignore[arg-type]
            response_text=_extract_speech_text(data),
            conversation_id=str(data.get("conversation_id", "")),
            intent=data.get("response", {}).get("intent", {}).get("name") or None,
            intent_error=data.get("response", {}).get("intent_error") or None,
        )
