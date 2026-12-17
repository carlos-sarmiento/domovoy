from pathlib import Path
from unittest.mock import patch

import pytest

from domovoy.cli_secrets import decrypt_secrets_file, edit_secrets_file, encrypt_secrets_file
from domovoy.core.services.secrets.crypto import (
    decrypt_data,
    encrypt_data,
    generate_fernet_key,
    is_encrypted,
)


class TestSecretsEncryptCli:
    def test_encrypt_plain_file(self, tmp_path, monkeypatch):
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: value")
        key = generate_fernet_key()
        monkeypatch.setenv("DOMOVOY_VAULT_KEY", key)

        encrypt_secrets_file(str(secrets_file), fernet_key=key)

        content = secrets_file.read_text()
        assert is_encrypted(content)

    def test_encrypt_already_encrypted_raises(self, tmp_path):
        key = generate_fernet_key()
        encrypted = encrypt_data("key: value", fernet_key=key)
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text(encrypted)

        with pytest.raises(ValueError, match="already encrypted"):
            encrypt_secrets_file(str(secrets_file), fernet_key=key)


class TestSecretsDecryptCli:
    def test_decrypt_encrypted_file(self, tmp_path):
        key = generate_fernet_key()
        encrypted = encrypt_data("key: value", fernet_key=key)
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text(encrypted)

        decrypt_secrets_file(str(secrets_file), fernet_key=key)

        content = secrets_file.read_text()
        assert not is_encrypted(content)
        assert "key: value" in content

    def test_decrypt_plain_file_raises(self, tmp_path):
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: value")
        key = generate_fernet_key()

        with pytest.raises(ValueError, match="not encrypted"):
            decrypt_secrets_file(str(secrets_file), fernet_key=key)


class TestSecretsEditCli:
    """Tests for the decrypt → $EDITOR → re-encrypt flow (previously untested)."""

    def test_edit_round_trips_content(self, tmp_path):
        """A successful editor run re-encrypts the edited plaintext."""
        key = generate_fernet_key()
        original = "key: original_value"
        edited_yaml = "key: edited_value"
        encrypted = encrypt_data(original, fernet_key=key)
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text(encrypted)

        def fake_editor(cmd, **_kwargs):
            # Simulate the editor writing new content to the temp file.
            Path(cmd[-1]).write_text(edited_yaml)
            class _Result:
                returncode = 0
            return _Result()

        with patch("domovoy.cli_secrets.subprocess.run", side_effect=fake_editor):
            edit_secrets_file(str(secrets_file), fernet_key=key)

        result = secrets_file.read_text()
        assert is_encrypted(result)
        decrypted = decrypt_data(result, fernet_key=key)
        assert "edited_value" in decrypted

    def test_edit_plain_file_raises(self, tmp_path):
        """Editing a non-encrypted file should raise immediately."""
        key = generate_fernet_key()
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: plain")

        with pytest.raises(ValueError, match="not encrypted"):
            edit_secrets_file(str(secrets_file), fernet_key=key)

    def test_edit_editor_nonzero_exit_leaves_file_unchanged(self, tmp_path):
        """A non-zero editor exit code must NOT re-encrypt (safe abort)."""
        key = generate_fernet_key()
        original_yaml = "key: untouched"
        encrypted = encrypt_data(original_yaml, fernet_key=key)
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text(encrypted)

        class _FailResult:
            returncode = 1

        with patch("domovoy.cli_secrets.subprocess.run", return_value=_FailResult()):
            with pytest.raises(ValueError, match="Editor exited"):
                edit_secrets_file(str(secrets_file), fernet_key=key)

        # Original encrypted content must still be intact.
        after = secrets_file.read_text()
        assert is_encrypted(after)
        assert decrypt_data(after, fernet_key=key) == original_yaml

    def test_edit_invalid_yaml_raises_without_saving(self, tmp_path):
        """If the editor produces invalid YAML, re-encryption is skipped."""
        key = generate_fernet_key()
        original_yaml = "key: safe"
        encrypted = encrypt_data(original_yaml, fernet_key=key)
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text(encrypted)

        def bad_yaml_editor(cmd, **_kwargs):
            Path(cmd[-1]).write_text(": bad: [yaml")
            class _Result:
                returncode = 0
            return _Result()

        with patch("domovoy.cli_secrets.subprocess.run", side_effect=bad_yaml_editor):
            with pytest.raises(ValueError, match="invalid YAML"):
                edit_secrets_file(str(secrets_file), fernet_key=key)

        # Vault file must still contain the original encrypted content.
        after = secrets_file.read_text()
        assert is_encrypted(after)
        assert decrypt_data(after, fernet_key=key) == original_yaml
