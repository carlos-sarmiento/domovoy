import pytest

from domovoy.core.services.secrets.crypto import encrypt_data, generate_fernet_key
from domovoy.core.services.secrets.exceptions import SecretNotFoundError
from domovoy.core.services.secrets.vault import SecretsVault


class TestSecretsVaultPlainYaml:
    def test_load_flat_secrets(self, tmp_path):
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("api_key: secret123\nwebhook: abc")
        vault = SecretsVault(str(secrets_file))
        vault.load()
        assert vault.get("api_key") == "secret123"
        assert vault.get("webhook") == "abc"

    def test_load_nested_secrets(self, tmp_path):
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("service:\n  api_key: nested_secret\n  other: value")
        vault = SecretsVault(str(secrets_file))
        vault.load()
        assert vault.get("service.api_key") == "nested_secret"
        assert vault.get("service.other") == "value"

    def test_missing_key_raises(self, tmp_path):
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: value")
        vault = SecretsVault(str(secrets_file))
        vault.load()
        with pytest.raises(SecretNotFoundError):
            vault.get("nonexistent")

    def test_missing_file_marks_unavailable(self):
        vault = SecretsVault("/nonexistent/path/secrets.yml")
        vault.load()
        assert vault.is_available is False


class TestSecretsVaultEncrypted:
    def test_load_encrypted_with_fernet_key(self, tmp_path):
        key = generate_fernet_key()
        plaintext = "api_key: encrypted_secret"
        encrypted = encrypt_data(plaintext, fernet_key=key)
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text(encrypted)

        vault = SecretsVault(str(secrets_file), fernet_key=key)
        vault.load()
        assert vault.get("api_key") == "encrypted_secret"

    def test_load_encrypted_with_password_file(self, tmp_path):
        password = "my-secure-password"
        plaintext = "secret: from_password"
        encrypted = encrypt_data(plaintext, password=password)

        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text(encrypted)
        password_file = tmp_path / ".vault_pass"
        password_file.write_text(password)

        vault = SecretsVault(str(secrets_file), password_file=str(password_file))
        vault.load()
        assert vault.get("secret") == "from_password"

    def test_wrong_key_marks_unavailable(self, tmp_path):
        key1 = generate_fernet_key()
        key2 = generate_fernet_key()
        encrypted = encrypt_data("key: value", fernet_key=key1)
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text(encrypted)

        vault = SecretsVault(str(secrets_file), fernet_key=key2)
        vault.load()
        assert vault.is_available is False

    def test_encrypted_no_key_marks_unavailable(self, tmp_path):
        key = generate_fernet_key()
        encrypted = encrypt_data("key: value", fernet_key=key)
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text(encrypted)

        vault = SecretsVault(str(secrets_file))
        vault.load()
        assert vault.is_available is False


class TestSecretsVaultHotReload:
    def test_reload_updates_secrets(self, tmp_path):
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: original")
        vault = SecretsVault(str(secrets_file))
        vault.load()
        assert vault.get("key") == "original"

        secrets_file.write_text("key: updated")
        vault.load()
        assert vault.get("key") == "updated"

    def test_reload_failure_keeps_previous_secrets(self, tmp_path):
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: original")
        vault = SecretsVault(str(secrets_file))
        vault.load()
        assert vault.get("key") == "original"

        secrets_file.write_text(": invalid: yaml: [")
        vault.load()
        assert vault.get("key") == "original"
