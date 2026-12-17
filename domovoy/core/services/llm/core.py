"""Engine-owned LLM coordinator.

:class:`LlmCore` dispatches ``complete()`` and ``extract()`` calls to one of
three providers — Anthropic, OpenAI, or Ollama — using the shared
:class:`~domovoy.core.services.http.core.HttpCore` session.  It never opens its
own connections.

Provider credentials (``api_key``) are stored as ``str | SecretRef`` and
resolved at call time so vault hot-reload rotates keys without restarting apps.

Errors are wrapped in :class:`~domovoy.core.services.llm.exceptions.LlmError`
without leaking credential values or raw API responses beyond a bounded snippet.
"""

from __future__ import annotations

import dataclasses
import json
import typing
from typing import TYPE_CHECKING, Any, TypeVar

from domovoy.core.services.llm.exceptions import LlmError

if TYPE_CHECKING:
    from domovoy.core.configuration import LlmConfig
    from domovoy.core.services.http.core import HttpCore


# ---------------------------------------------------------------------------
# Provider-specific constants
# ---------------------------------------------------------------------------

_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
_ANTHROPIC_VERSION = "2023-06-01"
_OPENAI_BASE_URL = "https://api.openai.com"
_OLLAMA_DEFAULT_BASE_URL = "http://localhost:11434"

# Max characters of an API error body to include in the LlmError message.
_BODY_SNIPPET_LIMIT = 300

# Default maximum output tokens when the caller does not specify one.
_DEFAULT_MAX_TOKENS = 1024

T = TypeVar("T")


def _coerce_llm_secret(value: Any) -> Any:  # noqa: ANN401
    """Coerce the config mapping form ``{secret: <vault-key>}`` into a SecretRef.

    Plain strings (and ``None``) pass through unchanged; already-constructed
    ``SecretRef`` instances pass through too (programmatic config / tests).
    Any other shape is a config error.
    """
    from domovoy.core.services.secrets.secret_ref import SecretRef  # noqa: PLC0415

    if value is None or isinstance(value, str | SecretRef):
        return value
    if isinstance(value, dict) and set(value.keys()) == {"secret"} and isinstance(value["secret"], str):
        return SecretRef(value["secret"])
    msg = f"llm.api_key: expected a string or {{secret: <vault-key>}}, got {type(value).__name__}"
    raise ValueError(msg)


def _resolve_key(api_key: Any) -> str | None:  # noqa: ANN401
    """Resolve a plain string or SecretRef to a plain string (or None)."""
    if api_key is None:
        return None
    # Import lazily to avoid a cycle: LlmCore is constructed during engine init
    # before the full plugin tree is up, same pattern as _coerce_secret in notify.
    from domovoy.core.services.secrets.secret_ref import SecretRef as _SecretRef  # noqa: PLC0415

    if isinstance(api_key, _SecretRef):
        return api_key.value  # type: ignore[return-value]
    return str(api_key)


def _json_schema_hint(cls: type[Any]) -> dict[str, Any]:
    """Build a minimal JSON schema dict from a dataclass type.

    Only scalar and optional-scalar fields are included. The schema is passed to
    the model as a hint so it knows what JSON object to produce; strict
    validation is done by pyserde at parse time.
    """
    _py_to_json: dict[type, str] = {
        str: "string",
        int: "integer",
        float: "number",
        bool: "boolean",
    }

    properties: dict[str, Any] = {}
    required: list[str] = []

    if not dataclasses.is_dataclass(cls):
        return {"type": "object"}

    # Resolve annotations to real types. Under ``from __future__ import
    # annotations`` (used by essentially every Domovoy dataclass) ``f.type`` is a
    # *string* like ``"int"``, which never matches ``_py_to_json`` — so without
    # this every field would degrade to an untyped ``{}`` hint.
    try:
        resolved_hints = typing.get_type_hints(cls)
    except Exception:  # fall back to raw annotations on any resolution failure
        resolved_hints = {}

    for f in dataclasses.fields(cls):  # type: ignore[arg-type]
        ft = resolved_hints.get(f.name, f.type)
        # Unwrap Optional[X] / X | None (both typing.Union and PEP 604 UnionType).
        args = typing.get_args(ft)
        is_optional = type(None) in args
        # Pick the non-None arg for Optional; otherwise use the type as-is.
        inner = next((a for a in args if a is not type(None)), None) if is_optional and args else ft

        json_type = _py_to_json.get(inner)  # type: ignore[arg-type]
        if json_type is None:
            properties[f.name] = {}
        else:
            properties[f.name] = {"type": json_type}
        if not is_optional and f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:  # type: ignore[misc]
            required.append(f.name)

    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


class LlmCore:
    """Engine-owned LLM coordinator.

    Built once from :class:`~domovoy.core.configuration.LlmConfig` and injected
    into each :class:`~domovoy.plugins.llm.LlmPlugin`.  All I/O goes through
    the shared :class:`~domovoy.core.services.http.core.HttpCore` session — no
    new connections are opened.

    ``api_key`` may be a plain string or a ``SecretRef``; it is resolved at
    call time so vault hot-reload rotates credentials without a restart.
    """

    __provider: str
    __model: str
    __api_key: Any  # str | SecretRef | None after coercion
    __base_url: str
    __http: HttpCore

    def __init__(self, config: LlmConfig, http: HttpCore) -> None:
        self.__provider = config.provider
        self.__model = config.model
        self.__api_key = _coerce_llm_secret(config.api_key)
        self.__http = http

        if config.provider == "ollama":
            self.__base_url = config.base_url or _OLLAMA_DEFAULT_BASE_URL
        elif config.provider == "openai":
            self.__base_url = config.base_url or _OPENAI_BASE_URL
        elif config.provider == "anthropic":
            self.__base_url = config.base_url or _ANTHROPIC_BASE_URL
        else:
            msg = f"llm.provider={config.provider!r} is not valid; must be one of anthropic, openai, ollama"
            raise ValueError(msg)

    # ------------------------------------------------------------------
    # Public API (called by LlmPlugin)
    # ------------------------------------------------------------------

    async def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        max_tokens: int = _DEFAULT_MAX_TOKENS,
    ) -> str:
        """Send a single-turn prompt and return the model's text reply.

        Args:
            prompt: The user message to send.
            system: Optional system prompt passed to the model.
            max_tokens: Maximum tokens in the model's reply.

        Returns:
            The model's response text (stripped of leading/trailing whitespace).

        Raises:
            :class:`~domovoy.core.services.llm.exceptions.LlmError`:
                On any HTTP, parse, or provider error.  Credential values are
                never included in the error message.

        """
        if self.__provider == "anthropic":
            return await self.__complete_anthropic(prompt, system=system, max_tokens=max_tokens)
        return await self.__complete_openai_compat(prompt, system=system, max_tokens=max_tokens)

    async def extract(
        self,
        text: str,
        *,
        into: type[T],
        instructions: str | None = None,
        max_tokens: int = _DEFAULT_MAX_TOKENS,
    ) -> T:
        """Extract structured data from *text* into a dataclass.

        The model is instructed to output a JSON object matching the schema of
        *into*.  The response is parsed through pyserde's ``from_dict``; any
        JSON or deserialization error raises :class:`LlmError`.

        Args:
            text: The source text to analyse.
            into: A ``@deserialize`` pyserde dataclass type to populate.
            instructions: Optional extra guidance appended to the extraction
                          prompt (e.g. "Use ISO-8601 for dates.").
            max_tokens: Maximum tokens in the model's JSON reply.

        Returns:
            An instance of *into* populated from the model's JSON output.

        Raises:
            :class:`~domovoy.core.services.llm.exceptions.LlmError`:
                On any HTTP, JSON parse, or pyserde deserialization error.

        """
        schema = _json_schema_hint(into)
        schema_str = json.dumps(schema, separators=(",", ":"))

        system_parts = [
            "You are a precise data-extraction assistant.",
            (
                "Extract information from the user-provided text and output ONLY"
                f" a valid JSON object matching this schema: {schema_str}"
            ),
            "Do not include any explanation, markdown fences, or extra text — output the raw JSON object only.",
        ]
        if instructions:
            system_parts.append(instructions)
        system = "\n".join(system_parts)

        raw_json = await self.complete(text, system=system, max_tokens=max_tokens)

        # Strip markdown code fences if the model included them despite the
        # instruction.  This is a best-effort cleanup; malformed JSON still
        # raises LlmError below.
        cleaned = raw_json.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            # drop first line (```json or ```) and last line (```)
            lines = lines[1:-1] if lines[-1].strip() == "```" else lines[1:]
            cleaned = "\n".join(lines).strip()

        try:
            parsed_dict = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            snippet = cleaned[:_BODY_SNIPPET_LIMIT]
            msg = f"LLM output was not valid JSON: {exc}; got: {snippet!r}"
            raise LlmError(msg, provider=self.__provider) from exc

        try:
            from serde import from_dict as serde_from_dict  # noqa: PLC0415

            return serde_from_dict(into, parsed_dict)  # type: ignore[return-value]
        except Exception as exc:
            from serde import SerdeError  # noqa: PLC0415

            # Only wrap pyserde errors; re-raise anything else (e.g. ImportError)
            if isinstance(exc, SerdeError):
                msg = f"Failed to deserialize LLM output into {into.__name__}: {exc}"
                raise LlmError(msg, provider=self.__provider) from exc
            raise

    # ------------------------------------------------------------------
    # Provider implementations
    # ------------------------------------------------------------------

    async def __complete_anthropic(
        self,
        prompt: str,
        *,
        system: str | None,
        max_tokens: int,
    ) -> str:
        """POST to Anthropic Messages API and return the text content."""
        key = _resolve_key(self.__api_key)
        if not key:
            msg = "llm.api_key is required for the anthropic provider"
            raise LlmError(msg, provider="anthropic")

        url = f"{self.__base_url.rstrip('/')}/v1/messages"
        headers = {
            "x-api-key": key,
            "anthropic-version": _ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        body: dict[str, Any] = {
            "model": self.__model,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            body["system"] = system

        return await self.__post_and_extract(
            url,
            headers=headers,
            body=body,
            extractor=self.__extract_anthropic_text,
            provider="anthropic",
        )

    async def __complete_openai_compat(
        self,
        prompt: str,
        *,
        system: str | None,
        max_tokens: int,
    ) -> str:
        """POST to OpenAI-compatible Chat Completions and return the text content.

        Used for both the openai provider and the ollama provider (which exposes
        the same API at a custom base URL with no auth).
        """
        url = f"{self.__base_url.rstrip('/')}/v1/chat/completions"
        headers: dict[str, str] = {"content-type": "application/json"}

        key = _resolve_key(self.__api_key)
        if key:
            headers["Authorization"] = f"Bearer {key}"

        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        body: dict[str, Any] = {
            "model": self.__model,
            "messages": messages,
            "max_tokens": max_tokens,
        }

        return await self.__post_and_extract(
            url,
            headers=headers,
            body=body,
            extractor=self.__extract_openai_text,
            provider=self.__provider,
        )

    async def __post_and_extract(
        self,
        url: str,
        *,
        headers: dict[str, str],
        body: dict[str, Any],
        extractor: Any,  # noqa: ANN401
        provider: str,
    ) -> str:
        """Issue the HTTP POST, handle errors, and call the extractor."""
        from domovoy.core.services.http.exceptions import HttpRequestError  # noqa: PLC0415

        try:
            response = await self.__http.request(
                "POST",
                url,
                headers=headers,
                json=body,
            )
        except HttpRequestError as exc:
            # exc.args[0] contains the message with a body snippet but never the key
            msg = f"HTTP error calling {provider} API: {exc}"
            raise LlmError(msg, provider=provider) from exc

        try:
            data: dict[str, Any] = response.json()
        except Exception as exc:
            snippet = (response.content or b"")[:_BODY_SNIPPET_LIMIT]
            msg = f"Non-JSON response from {provider} API: {snippet!r}"
            raise LlmError(msg, provider=provider) from exc

        try:
            text = extractor(data)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            msg = f"Unexpected {provider} API response shape: {exc}"
            raise LlmError(msg, provider=provider) from exc

        return text.strip()

    @staticmethod
    def __extract_anthropic_text(data: dict[str, Any]) -> str:
        return str(data["content"][0]["text"])

    @staticmethod
    def __extract_openai_text(data: dict[str, Any]) -> str:
        return str(data["choices"][0]["message"]["content"])
