import base64

from domovoy.core.services.secrets.crypto import (
    VAULT_HEADER_PREFIX,
    encrypt_data,
    decrypt_data,
    generate_fernet_key,
    derive_fernet_key_from_password,
    is_encrypted,
)


class TestGenerateKey:
    def test_generate_fernet_key_returns_valid_base64(self):
        key = generate_fernet_key()
        decoded = base64.urlsafe_b64decode(key)
        assert len(decoded) == 32

    def test_generate_fernet_key_returns_different_keys(self):
        key1 = generate_fernet_key()
        key2 = generate_fernet_key()
        assert key1 != key2


class TestDeriveKey:
    def test_derive_key_from_password_returns_valid_fernet_key(self):
        key, salt = derive_fernet_key_from_password("my-password")
        decoded = base64.urlsafe_b64decode(key)
        assert len(decoded) == 32

    def test_derive_key_deterministic_with_same_salt(self):
        key1, salt = derive_fernet_key_from_password("my-password")
        key2, _ = derive_fernet_key_from_password("my-password", salt=salt)
        assert key1 == key2

    def test_derive_key_different_with_different_password(self):
        key1, salt = derive_fernet_key_from_password("password1")
        key2, _ = derive_fernet_key_from_password("password2", salt=salt)
        assert key1 != key2


class TestEncryptDecrypt:
    def test_roundtrip_with_direct_key(self):
        key = generate_fernet_key()
        plaintext = "api_key: secret123\nnested:\n  value: hello"
        encrypted = encrypt_data(plaintext, fernet_key=key)
        decrypted = decrypt_data(encrypted, fernet_key=key)
        assert decrypted == plaintext

    def test_roundtrip_with_password(self):
        plaintext = "secret: value"
        encrypted = encrypt_data(plaintext, password="my-password")
        decrypted = decrypt_data(encrypted, password="my-password")
        assert decrypted == plaintext

    def test_encrypted_data_has_vault_header(self):
        key = generate_fernet_key()
        encrypted = encrypt_data("data", fernet_key=key)
        assert encrypted.startswith(VAULT_HEADER_PREFIX)

    def test_decrypt_with_wrong_key_raises(self):
        key1 = generate_fernet_key()
        key2 = generate_fernet_key()
        encrypted = encrypt_data("data", fernet_key=key1)
        import pytest

        with pytest.raises(Exception):
            decrypt_data(encrypted, fernet_key=key2)

    def test_encrypt_requires_key_or_password(self):
        import pytest

        with pytest.raises(ValueError):
            encrypt_data("data")

    def test_decrypt_requires_key_or_password(self):
        import pytest

        with pytest.raises(ValueError):
            decrypt_data("data")


class TestIsEncrypted:
    def test_encrypted_content_detected(self):
        key = generate_fernet_key()
        encrypted = encrypt_data("data", fernet_key=key)
        assert is_encrypted(encrypted) is True

    def test_plain_yaml_not_detected(self):
        assert is_encrypted("key: value\nnested:\n  a: b") is False

    def test_empty_string_not_detected(self):
        assert is_encrypted("") is False
