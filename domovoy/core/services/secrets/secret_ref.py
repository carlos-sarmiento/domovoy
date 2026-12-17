from __future__ import annotations

from collections.abc import Callable

from domovoy.core.services.secrets.exceptions import SecretsUnavailableError


class SecretRef:
    __slots__ = ("_key", "_vault_getter")

    def __init__(self, key: str) -> None:
        self._key = key
        self._vault_getter: Callable[[str], str] | None = None

    @property
    def key(self) -> str:
        return self._key

    @property
    def value(self) -> str:
        if self._vault_getter is None:
            raise SecretsUnavailableError
        return self._vault_getter(self._key)

    def _bind(self, vault_getter: Callable[[str], str]) -> None:
        self._vault_getter = vault_getter

    def __str__(self) -> str:
        # __str__ must NOT resolve the value — any implicit coercion (f-strings,
        # str.format kwargs, print, json.dumps default=str, exception messages) would leak
        # the plaintext into logs and the MCP/GraphQL log APIs.  Callers that genuinely
        # need the value must use .value explicitly.
        return repr(self)

    def __repr__(self) -> str:
        return f'SecretRef("{self._key}")'
