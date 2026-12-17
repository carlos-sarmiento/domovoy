"""Regression tests for vault hardening.

Each test class covers one or more hardening fixes.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from domovoy.core.services.secrets.crypto import (
    VAULT_HEADER_DIRECT,
    VAULT_HEADER_PBKDF2,
    VAULT_HEADER_PREFIX,
    decrypt_data,
    encrypt_data,
    generate_fernet_key,
)
from domovoy.core.services.secrets.exceptions import (
    SecretNotFoundError,
    SecretTypeError,
    SecretsUnavailableError,
)
from domovoy.core.services.secrets.secret_ref import SecretRef
from domovoy.core.services.secrets.vault import SecretsVault, bind_secret_refs


# ---------------------------------------------------------------------------
# __str__ must not leak the secret value
# ---------------------------------------------------------------------------


class TestSecretRefStrLeak:
    def test_str_does_not_return_value(self, tmp_path):
        """str(SecretRef) must never resolve the vault — even when bound."""
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("my_secret: super_sensitive_value")
        vault = SecretsVault(str(secrets_file))
        vault.load()

        ref = SecretRef("my_secret")
        ref._bind(vault.get)  # noqa: SLF001

        result = str(ref)
        assert "super_sensitive_value" not in result, (
            "__str__ leaked the plaintext value"
        )

    def test_str_returns_repr_form(self):
        """str(SecretRef('key')) should be the same as repr()."""
        ref = SecretRef("api_key")
        assert str(ref) == repr(ref)
        assert "api_key" in str(ref)

    def test_str_safe_when_unbound(self):
        """str() on an unbound SecretRef must not raise."""
        ref = SecretRef("some_key")
        result = str(ref)
        assert "some_key" in result
        assert "SecretRef" in result

    def test_fstring_does_not_resolve_value(self, tmp_path):
        """f-string interpolation is an implicit __format__ -> __str__ call."""
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("token: my_actual_token")
        vault = SecretsVault(str(secrets_file))
        vault.load()

        ref = SecretRef("token")
        ref._bind(vault.get)  # noqa: SLF001

        interpolated = f"config: {ref}"
        assert "my_actual_token" not in interpolated


# ---------------------------------------------------------------------------
# explicit --password-file must beat DOMOVOY_VAULT_KEY
# ---------------------------------------------------------------------------


class TestKeyResolutionPriority:
    def test_password_file_beats_env_vault_key(self, tmp_path):
        """When --password-file is supplied and DOMOVOY_VAULT_KEY is in the env,
        the password file must win so that the explicit user intent is honoured."""
        from domovoy.cli_secrets import _resolve_key  # noqa: PLC0415

        password_file = tmp_path / ".vault_pass"
        password_file.write_text("correct-password")

        # Simulate a stray DOMOVOY_VAULT_KEY in the environment.
        with patch.dict(os.environ, {"DOMOVOY_VAULT_KEY": "some-direct-fernet-key"}):
            key, password = _resolve_key(password_file=str(password_file))

        # Should return None for the key and the password from the file.
        assert key is None
        assert password == "correct-password"

    def test_env_vault_password_file_beats_direct_key(self, tmp_path):
        """DOMOVOY_VAULT_PASSWORD_FILE should beat DOMOVOY_VAULT_KEY."""
        from domovoy.cli_secrets import _resolve_key  # noqa: PLC0415

        password_file = tmp_path / ".vault_pass"
        password_file.write_text("env-password")

        with patch.dict(
            os.environ,
            {
                "DOMOVOY_VAULT_KEY": "some-direct-fernet-key",
                "DOMOVOY_VAULT_PASSWORD_FILE": str(password_file),
            },
        ):
            key, password = _resolve_key()

        assert key is None
        assert password == "env-password"

    def test_direct_key_used_when_no_password_file(self, tmp_path):
        """When no password file exists anywhere, DOMOVOY_VAULT_KEY should be used."""
        from domovoy.cli_secrets import _resolve_key  # noqa: PLC0415

        fernet_key = generate_fernet_key()
        with patch.dict(os.environ, {"DOMOVOY_VAULT_KEY": fernet_key}):
            key, password = _resolve_key()

        assert key == fernet_key
        assert password is None


# ---------------------------------------------------------------------------
# vault failure semantics — is_available + exception types
# ---------------------------------------------------------------------------


class TestVaultFailureSemantics:
    def test_initial_load_failure_raises_secrets_unavailable(self, tmp_path):
        """A vault that never loaded must raise SecretsUnavailableError, not
        SecretNotFoundError, so the diagnostic points at the vault setup."""
        vault = SecretsVault("/nonexistent/path/secrets.yml")
        vault.load()
        assert vault.is_available is False
        with pytest.raises(SecretsUnavailableError):
            vault.get("any_key")

    def test_yaml_parse_failure_marks_unavailable(self, tmp_path):
        """A YAML parse error on the first load must set is_available = False."""
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text(": invalid: yaml: [")
        vault = SecretsVault(str(secrets_file))
        vault.load()
        assert vault.is_available is False

    def test_yaml_parse_failure_on_reload_marks_unavailable(self, tmp_path):
        """A YAML parse error on a *reload* must set is_available = False (an
        inconsistency fix — the old code left it True)."""
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: value")
        vault = SecretsVault(str(secrets_file))
        vault.load()
        assert vault.is_available is True

        secrets_file.write_text(": invalid: yaml: [")
        vault.load()
        assert vault.is_available is False

    def test_non_mapping_yaml_marks_unavailable(self, tmp_path):
        """A YAML file containing a list instead of a mapping must mark the vault
        unavailable (previously left is_available unchanged)."""
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("- item1\n- item2\n")
        vault = SecretsVault(str(secrets_file))
        vault.load()
        assert vault.is_available is False

    def test_decrypt_failure_marks_unavailable(self, tmp_path):
        """A wrong decryption key must mark the vault unavailable."""
        key1 = generate_fernet_key()
        key2 = generate_fernet_key()
        encrypted = encrypt_data("key: value", fernet_key=key1)
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text(encrypted)

        vault = SecretsVault(str(secrets_file), fernet_key=key2)
        vault.load()
        assert vault.is_available is False

    def test_stale_secrets_served_after_reload_failure(self, tmp_path):
        """Stale secrets are still accessible after a failed reload (documented
        behaviour), but is_available must be False to signal degraded state."""
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: original_value")
        vault = SecretsVault(str(secrets_file))
        vault.load()
        assert vault.get("key") == "original_value"

        secrets_file.write_text(": bad: yaml: [")
        vault.load()
        # Stale data still served
        assert vault.get("key") == "original_value"
        # But is_available correctly reflects the degraded state
        assert vault.is_available is False


# ---------------------------------------------------------------------------
# malformed vault file raises descriptive ValueError
# ---------------------------------------------------------------------------


class TestMalformedVaultFile:
    def test_pbkdf2_header_only_raises_value_error(self):
        """A PBKDF2 file with only the header line must raise a descriptive
        ValueError, not a bare IndexError."""
        with pytest.raises(ValueError, match="malformed"):
            decrypt_data(
                VAULT_HEADER_PBKDF2,
                password="any-password",
            )

    def test_direct_header_only_raises_value_error(self):
        """A DIRECT file with only the header line must raise a descriptive
        ValueError, not a bare IndexError."""
        key = generate_fernet_key()
        with pytest.raises(ValueError, match="malformed"):
            decrypt_data(
                VAULT_HEADER_DIRECT,
                fernet_key=key,
            )

    def test_pbkdf2_header_plus_one_line_raises_value_error(self):
        """A PBKDF2 file missing the ciphertext line must raise a descriptive error."""
        content = f"{VAULT_HEADER_PBKDF2}\nfakesalt=="
        with pytest.raises(ValueError, match="malformed"):
            decrypt_data(content, password="any-password")


# ---------------------------------------------------------------------------
# non-string YAML scalars must raise SecretTypeError
# ---------------------------------------------------------------------------


class TestYamlScalarCoercion:
    def test_boolean_secret_raises_secret_type_error(self, tmp_path):
        """An unquoted `yes` in YAML is parsed as True (bool); the vault must
        reject it instead of returning the string 'True'."""
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("flag: yes\n")
        vault = SecretsVault(str(secrets_file))
        vault.load()
        with pytest.raises(SecretTypeError):
            vault.get("flag")

    def test_integer_secret_raises_secret_type_error(self, tmp_path):
        """An unquoted integer should raise SecretTypeError, not return '42'."""
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("port: 5432\n")
        vault = SecretsVault(str(secrets_file))
        vault.load()
        with pytest.raises(SecretTypeError):
            vault.get("port")

    def test_quoted_numeric_string_works(self, tmp_path):
        """A quoted string that looks like a number is fine and must be returned as-is."""
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text('pin: "0123"\n')
        vault = SecretsVault(str(secrets_file))
        vault.load()
        assert vault.get("pin") == "0123"


# ---------------------------------------------------------------------------
# missing password file raises ValueError, not raw FileNotFoundError
# ---------------------------------------------------------------------------


class TestMissingPasswordFileError:
    def test_missing_password_file_raises_value_error(self, tmp_path):
        """A missing --password-file must produce a ValueError with a helpful
        message, not a raw FileNotFoundError traceback."""
        from domovoy.cli_secrets import _resolve_key  # noqa: PLC0415

        with pytest.raises(ValueError, match="Cannot read vault password file"):
            _resolve_key(password_file=str(tmp_path / "nonexistent.pass"))

    def test_missing_env_password_file_raises_value_error(self, tmp_path):
        """Same behaviour when the path comes from DOMOVOY_VAULT_PASSWORD_FILE."""
        from domovoy.cli_secrets import _resolve_key  # noqa: PLC0415

        with patch.dict(
            os.environ,
            {"DOMOVOY_VAULT_PASSWORD_FILE": str(tmp_path / "nonexistent.pass")},
        ):
            with pytest.raises(ValueError, match="Cannot read vault password file"):
                _resolve_key()


# ---------------------------------------------------------------------------
# atomic write + permissions
# ---------------------------------------------------------------------------


class TestAtomicWrite:
    def test_encrypt_uses_atomic_write(self, tmp_path):
        """encrypt_secrets_file must not leave a partial file if we simulate an
        interruption — the original file must remain intact.  We can't inject a
        crash mid-write easily, so we verify the end state is valid YAML."""
        from domovoy.cli_secrets import encrypt_secrets_file  # noqa: PLC0415

        key = generate_fernet_key()
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("token: abc123\n")

        encrypt_secrets_file(str(secrets_file), fernet_key=key)
        content = secrets_file.read_text()
        assert content.startswith(VAULT_HEADER_PREFIX)

    def test_decrypt_sets_owner_only_permissions(self, tmp_path):
        """decrypt_secrets_file must set permissions to 0o600 on the output file."""
        from domovoy.cli_secrets import decrypt_secrets_file, encrypt_secrets_file  # noqa: PLC0415

        key = generate_fernet_key()
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("token: abc123\n")
        encrypt_secrets_file(str(secrets_file), fernet_key=key)

        decrypt_secrets_file(str(secrets_file), fernet_key=key)
        mode = secrets_file.stat().st_mode & 0o777
        assert mode == 0o600, f"Expected 0o600, got 0o{mode:o}"


# ---------------------------------------------------------------------------
# $EDITOR with arguments
# ---------------------------------------------------------------------------


class TestEditorWithArguments:
    def test_editor_with_flags_splits_correctly(self, tmp_path):
        """EDITOR='echo --flag' must not raise FileNotFoundError; the editor
        command should be split by shlex into ['echo', '--flag']."""
        from domovoy.cli_secrets import edit_secrets_file, encrypt_secrets_file  # noqa: PLC0415

        key = generate_fernet_key()
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: value\n")
        encrypt_secrets_file(str(secrets_file), fernet_key=key)

        # Use `echo` as the editor — it exits 0 and writes nothing, but with
        # the fix the file name is passed as a separate argument.  We
        # verify it doesn't raise FileNotFoundError (old behaviour when EDITOR
        # contained spaces but was treated as a single argv[0]).
        with patch.dict(os.environ, {"EDITOR": "echo --noop"}):
            # echo exits 0, so edit_secrets_file will try to re-encrypt the
            # original content (echo doesn't modify the file).  This should
            # succeed without error.
            edit_secrets_file(str(secrets_file), fernet_key=key)


# ---------------------------------------------------------------------------
# editor non-zero exit must raise, not silently discard edits
# ---------------------------------------------------------------------------


class TestEditorNonZeroExit:
    def test_editor_nonzero_exit_raises_value_error(self, tmp_path):
        """If the editor exits non-zero, edit_secrets_file must raise ValueError
        and NOT overwrite the vault file."""
        from domovoy.cli_secrets import edit_secrets_file, encrypt_secrets_file  # noqa: PLC0415

        key = generate_fernet_key()
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: original\n")
        encrypt_secrets_file(str(secrets_file), fernet_key=key)
        original_content = secrets_file.read_text()

        # false exits with code 1
        with patch.dict(os.environ, {"EDITOR": "false"}):
            with pytest.raises(ValueError, match="Editor exited"):
                edit_secrets_file(str(secrets_file), fernet_key=key)

        # Vault file must not have been altered
        assert secrets_file.read_text() == original_content

    def test_invalid_yaml_edit_raises_value_error(self, tmp_path):
        """If the editor produces invalid YAML, edit_secrets_file must raise
        ValueError before re-encrypting, to prevent corrupting the vault."""
        from domovoy.cli_secrets import edit_secrets_file, encrypt_secrets_file  # noqa: PLC0415

        key = generate_fernet_key()
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: value\n")
        encrypt_secrets_file(str(secrets_file), fernet_key=key)
        original_content = secrets_file.read_text()

        # Use a script that writes invalid YAML then exits 0
        bad_editor = tmp_path / "bad_editor.sh"
        bad_editor.write_text("#!/bin/sh\nprintf ': invalid: [\\n' > \"$1\"\n")
        bad_editor.chmod(0o755)

        with patch.dict(os.environ, {"EDITOR": str(bad_editor)}):
            with pytest.raises(ValueError, match="invalid YAML"):
                edit_secrets_file(str(secrets_file), fernet_key=key)

        # Vault must be unchanged
        assert secrets_file.read_text() == original_content


# ---------------------------------------------------------------------------
# VAULT_HEADER constants should NOT accidentally change value
# ---------------------------------------------------------------------------


class TestVaultHeaderConstants:
    def test_direct_header_contains_aes256_label(self):
        """The on-disk header label must remain AES256 for compatibility."""
        assert "AES256" in VAULT_HEADER_DIRECT
        assert VAULT_HEADER_PREFIX in VAULT_HEADER_DIRECT

    def test_pbkdf2_header_contains_aes256_label(self):
        assert "AES256" in VAULT_HEADER_PBKDF2
        assert "PBKDF2" in VAULT_HEADER_PBKDF2


# ---------------------------------------------------------------------------
# Nested SecretRef binding (already-fixed verification)
# ---------------------------------------------------------------------------


class TestNestedSecretRefBinding:
    def test_secret_ref_inside_list(self, tmp_path):
        """SecretRef nested inside a list must be bound during bind_secret_refs."""
        import dataclasses  # noqa: PLC0415

        @dataclasses.dataclass
        class Config:
            tokens: list

        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("tok: list_token_value")
        vault = SecretsVault(str(secrets_file))
        vault.load()

        ref = SecretRef("tok")
        cfg = Config(tokens=[ref])
        bind_secret_refs(cfg, vault)
        assert ref.value == "list_token_value"

    def test_secret_ref_inside_nested_dataclass(self, tmp_path):
        """SecretRef nested inside a nested dataclass must be bound."""
        import dataclasses  # noqa: PLC0415

        @dataclasses.dataclass
        class Inner:
            api_key: SecretRef

        @dataclasses.dataclass
        class Outer:
            inner: Inner

        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("nested_key: nested_value")
        vault = SecretsVault(str(secrets_file))
        vault.load()

        ref = SecretRef("nested_key")
        cfg = Outer(inner=Inner(api_key=ref))
        bind_secret_refs(cfg, vault)
        assert ref.value == "nested_value"
