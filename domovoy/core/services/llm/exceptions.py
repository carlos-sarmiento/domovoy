"""LLM service exceptions."""

from __future__ import annotations


class LlmError(Exception):
    """Raised when an LLM API call fails or returns an unexpected response.

    The error message describes the failure without including token values or
    other sensitive credential material.  Check the :attr:`provider` attribute
    to distinguish provider-level errors from local parsing failures.
    """

    def __init__(self, message: str, *, provider: str) -> None:
        super().__init__(message)
        self.provider = provider

    def __repr__(self) -> str:
        return f"LlmError({self.args[0]!r}, provider={self.provider!r})"
