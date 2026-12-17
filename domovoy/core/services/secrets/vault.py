from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from pathlib import Path

import yaml

from domovoy.core.logging import get_logger
from domovoy.core.services.secrets.crypto import decrypt_data, is_encrypted
from domovoy.core.services.secrets.exceptions import (
    SecretNotFoundError,
    SecretsUnavailableError,
    SecretTypeError,
)
from domovoy.core.services.secrets.secret_ref import SecretRef

_logcore = get_logger(__name__)


class SecretsVault:
    def __init__(
        self,
        secrets_file: str,
        *,
        fernet_key: str | None = None,
        password_file: str | None = None,
    ) -> None:
        self._secrets_file = secrets_file
        self._fernet_key = fernet_key
        self._password_file = password_file
        self._secrets: dict | None = None
        self._available = False

    @property
    def is_available(self) -> bool:
        return self._available

    def load(self) -> None:
        try:
            content = Path(self._secrets_file).read_text()
        except OSError:
            _logcore.error(
                "Cannot read secrets file: {path}",
                path=self._secrets_file,
            )
            self._available = False
            return

        if is_encrypted(content):
            content = self._decrypt(content)
            if content is None:
                return

        try:
            data = yaml.safe_load(content)
        except yaml.YAMLError:
            _logcore.error("Failed to parse secrets YAML from {path}", path=self._secrets_file)
            # On a reload, keep previous secrets (documented intent) but
            # reflect that the vault is NOT healthy — is_available must be False
            # whenever the last load attempt failed, regardless of whether stale
            # data is still being served.
            if self._secrets is not None:
                _logcore.warning(
                    "Keeping previous secrets after failed reload (vault is degraded)",
                )
            self._available = False
            return

        if not isinstance(data, dict):
            _logcore.error("Secrets file must contain a YAML mapping, got {type}", type=type(data).__name__)
            # Same as YAML parse failure — mark unavailable for consistency.
            if self._secrets is not None:
                _logcore.warning(
                    "Keeping previous secrets after failed reload (vault is degraded)",
                )
            self._available = False
            return

        self._secrets = data
        self._available = True
        _logcore.info("Secrets vault loaded from {path}", path=self._secrets_file)

    def _decrypt(self, content: str) -> str | None:
        password = self._read_password_file()

        if self._fernet_key is None and password is None:
            _logcore.error(
                "Secrets file is encrypted but no decryption key or password file is configured."
                " Set DOMOVOY_VAULT_KEY env var, DOMOVOY_VAULT_PASSWORD_FILE env var,"
                " or vault_password_file in config.yml.",
            )
            self._available = False
            return None

        try:
            return decrypt_data(
                content,
                fernet_key=self._fernet_key,
                password=password,
            )
        except Exception:
            _logcore.error("Failed to decrypt secrets file: {path}", path=self._secrets_file)
            self._available = False
            return None

    def _read_password_file(self) -> str | None:
        if self._password_file is None:
            return None
        try:
            return Path(self._password_file).read_text().strip()
        except OSError:
            _logcore.error(
                "Cannot read vault password file: {path}",
                path=self._password_file,
            )
            return None

    def get(self, key: str) -> str:
        # A configured vault that failed to load must raise SecretsUnavailableError,
        # not SecretNotFoundError.  The latter sends a developer hunting for a missing key
        # when the real problem is a bad password or a corrupt/missing file.
        if self._secrets is None:
            raise SecretsUnavailableError

        parts = key.split(".")
        current: object = self._secrets
        for part in parts:
            if not isinstance(current, dict) or part not in current:
                raise SecretNotFoundError(key)
            current = current[part]

        if isinstance(current, dict):
            raise SecretNotFoundError(key)

        # PyYAML 1.1 silently converts unquoted values like `0123` (octal),
        # `on`/`off`/`yes`/`no` (booleans), and plain integers to Python types.
        # Reject non-string scalars with a clear error so the user knows to quote
        # the value rather than silently receiving a corrupted string.
        if not isinstance(current, str):
            raise SecretTypeError(key, type(current))

        return current


def bind_secret_refs(config: object, vault: SecretsVault | None) -> None:
    if vault is None:
        return

    _bind_secret_refs(config, vault, set())


def _bind_secret_refs(config: object, vault: SecretsVault, seen: set[int]) -> None:
    obj_id = id(config)
    if obj_id in seen:
        return
    seen.add(obj_id)

    if isinstance(config, SecretRef):
        config._bind(vault.get)  # noqa: SLF001
        return

    if isinstance(config, str | bytes):
        return

    if isinstance(config, Mapping):
        values = config.values()
    elif dataclasses.is_dataclass(config) and not isinstance(config, type):
        values = (getattr(config, field.name) for field in dataclasses.fields(config))
    elif isinstance(config, Sequence):
        values = config
    elif hasattr(config, "__dict__"):
        values = vars(config).values()
    else:
        return

    for value in values:
        if isinstance(value, SecretRef):
            value._bind(vault.get)  # noqa: SLF001
        else:
            _bind_secret_refs(value, vault, seen)
