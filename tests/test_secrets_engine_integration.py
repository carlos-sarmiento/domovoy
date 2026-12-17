from dataclasses import dataclass

import pytest

from domovoy.applications import AppConfigBase
from domovoy.core.configuration import McpConfig, WebApiConfig
from domovoy.core.services.secrets.exceptions import SecretsUnavailableError
from domovoy.core.services.secrets.secret_ref import SecretRef
from domovoy.core.services.secrets.vault import SecretsVault, bind_secret_refs


@dataclass
class ConfigWithSecrets(AppConfigBase):
    api_key: SecretRef
    normal: str = "hello"


@dataclass
class ConfigWithNestedSecrets(AppConfigBase):
    api_key: SecretRef
    webhook: SecretRef


class TestSecretRefBinding:
    def test_bind_secret_refs_in_config(self, tmp_path):
        """Engine should walk config fields and bind SecretRef instances to the vault."""
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("my_api_key: secret123")
        vault = SecretsVault(str(secrets_file))
        vault.load()

        config = ConfigWithSecrets(api_key=SecretRef("my_api_key"))

        bind_secret_refs(config, vault)

        assert config.api_key.value == "secret123"
        assert config.normal == "hello"

    def test_bind_multiple_secret_refs(self, tmp_path):
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key1: val1\nkey2: val2")
        vault = SecretsVault(str(secrets_file))
        vault.load()

        config = ConfigWithNestedSecrets(
            api_key=SecretRef("key1"),
            webhook=SecretRef("key2"),
        )

        bind_secret_refs(config, vault)

        assert config.api_key.value == "val1"
        assert config.webhook.value == "val2"

    def test_bind_with_no_vault_is_noop(self):
        """When vault is None, binding should be a no-op (SecretRefs stay unbound)."""
        config = ConfigWithSecrets(api_key=SecretRef("key"))

        bind_secret_refs(config, None)

        with pytest.raises(SecretsUnavailableError):
            _ = config.api_key.value

    def test_bind_secret_refs_recurses_into_webapi_config(self, tmp_path):
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("mcp_token: rotated-secret")
        vault = SecretsVault(str(secrets_file))
        vault.load()

        config = WebApiConfig(mcp=McpConfig(enabled=True, auth_token=SecretRef("mcp_token")))

        bind_secret_refs(config, vault)

        assert isinstance(config.mcp.auth_token, SecretRef)
        assert config.mcp.auth_token.value == "rotated-secret"
