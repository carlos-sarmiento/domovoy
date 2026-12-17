"""App-facing LLM plugin — ``self.llm``.

Provides two methods:

- :meth:`LlmPlugin.complete` — single-turn prompt → text reply.
- :meth:`LlmPlugin.extract` — prompt → pyserde dataclass instance via the
  provider's JSON mode.

The provider, model, and credentials are configured under the ``llm:`` key in
``config.yml``.  When no ``llm:`` block is present the plugin is unavailable and
every call raises :class:`~domovoy.core.services.llm.exceptions.LlmError`.

Usage::

    text = await self.llm.complete("Summarise: " + long_text)

    @deserialize
    @dataclass
    class Weather:
        city: str
        temp_c: float

    w = await self.llm.extract(raw_api_json, into=Weather)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypeVar

from domovoy.core.services.llm.exceptions import LlmError
from domovoy.plugins.plugins import AppPlugin

if TYPE_CHECKING:
    from domovoy.core.app_infra import AppWrapper
    from domovoy.core.services.llm.core import LlmCore

__all__ = ["LlmError", "LlmPlugin"]

T = TypeVar("T")


class LlmPlugin(AppPlugin):
    """App-facing LLM plugin (``self.llm``).

    Wraps the engine-owned :class:`~domovoy.core.services.llm.core.LlmCore` so
    apps can call LLMs without managing provider configuration or HTTP sessions.
    When no ``llm:`` block is present in ``config.yml`` the core is ``None`` and
    every call raises :class:`LlmError` immediately.
    """

    __llm: LlmCore | None

    def __init__(
        self,
        name: str,
        wrapper: AppWrapper,
        llm_core: LlmCore | None,
    ) -> None:
        super().__init__(name, wrapper)
        self.__llm = llm_core

    def _require_core(self) -> LlmCore:
        if self.__llm is None:
            msg = "LLM is not configured. Add an 'llm:' block with provider, model, and api_key to config.yml."
            raise LlmError(msg, provider="<none>")
        return self.__llm

    async def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        max_tokens: int = 1024,
    ) -> str:
        """Send a single-turn prompt to the configured LLM and return its reply.

        Args:
            prompt: The user message to send to the model.
            system: Optional system prompt.  Supported by all providers.
            max_tokens: Maximum tokens in the model's reply.  Defaults to
                ``1024``; increase for long-form outputs.

        Returns:
            The model's response as a plain string (whitespace-stripped).

        Raises:
            :class:`LlmError`: When the LLM is not configured, the HTTP request
                fails, or the provider returns an unexpected response shape.
                Credential values are never exposed in the error message.

        """
        core = self._require_core()
        return await core.complete(prompt, system=system, max_tokens=max_tokens)

    async def extract(
        self,
        text: str,
        *,
        into: type[T],
        instructions: str | None = None,
        max_tokens: int = 1024,
    ) -> T:
        """Extract structured data from *text* into a pyserde dataclass.

        The model is asked to output a JSON object matching the schema of *into*.
        The response is parsed with pyserde's ``from_dict``; any JSON or
        deserialization failure raises :class:`LlmError`.

        Args:
            text: Source text to extract information from.
            into: A ``@deserialize`` pyserde dataclass type to populate.
            instructions: Optional extra guidance appended to the extraction
                          system prompt (e.g. ``"Use ISO-8601 for dates."``).
            max_tokens: Maximum tokens in the model's JSON reply.

        Returns:
            A populated instance of *into*.

        Raises:
            :class:`LlmError`: On HTTP error, JSON parse failure, or pyserde
                deserialization failure.  Credential values are never exposed.

        """
        core = self._require_core()
        return await core.extract(text, into=into, instructions=instructions, max_tokens=max_tokens)
