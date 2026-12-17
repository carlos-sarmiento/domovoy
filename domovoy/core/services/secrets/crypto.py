from __future__ import annotations

import base64
import os

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

VAULT_HEADER_PREFIX = "$DOMOVOY_VAULT"
# The "AES256" label refers to the 256 bits of total key material that
# Fernet uses (16-byte signing key + 16-byte AES key).  Fernet actually encrypts
# with AES-128-CBC + HMAC-SHA256.  The label is kept as-is for on-disk format
# compatibility; do not change it without a migration path and a new version field.
VAULT_HEADER_DIRECT = f"{VAULT_HEADER_PREFIX};1.0;AES256"
VAULT_HEADER_PBKDF2 = f"{VAULT_HEADER_PREFIX};1.0;AES256;PBKDF2"

_PBKDF2_ITERATIONS = 600_000


def generate_fernet_key() -> str:
    return Fernet.generate_key().decode()


def derive_fernet_key_from_password(
    password: str,
    *,
    salt: bytes | None = None,
) -> tuple[str, bytes]:
    if salt is None:
        salt = os.urandom(16)

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=_PBKDF2_ITERATIONS,
    )
    key = base64.urlsafe_b64encode(kdf.derive(password.encode()))
    return key.decode(), salt


def encrypt_data(
    plaintext: str,
    *,
    fernet_key: str | None = None,
    password: str | None = None,
) -> str:
    if fernet_key is None and password is None:
        msg = "Either fernet_key or password must be provided"
        raise ValueError(msg)

    if password is not None and fernet_key is None:
        derived_key, salt = derive_fernet_key_from_password(password)
        f = Fernet(derived_key.encode())
        ciphertext = f.encrypt(plaintext.encode())
        salt_b64 = base64.b64encode(salt).decode()
        ciphertext_b64 = ciphertext.decode()
        return f"{VAULT_HEADER_PBKDF2}\n{salt_b64}\n{ciphertext_b64}"

    # fernet_key is non-None here: both-None case raised above; password-only branch returned early
    assert fernet_key is not None  # noqa: S101
    f = Fernet(fernet_key.encode())
    ciphertext = f.encrypt(plaintext.encode())
    return f"{VAULT_HEADER_DIRECT}\n{ciphertext.decode()}"


def decrypt_data(
    encrypted: str,
    *,
    fernet_key: str | None = None,
    password: str | None = None,
) -> str:
    if fernet_key is None and password is None:
        msg = "Either fernet_key or password must be provided"
        raise ValueError(msg)

    lines = encrypted.strip().split("\n")
    header = lines[0]

    if header == VAULT_HEADER_PBKDF2:
        # Guard against truncated/malformed files that have only the header line.
        if len(lines) < 3:
            msg = f"Vault file is malformed (expected header + salt + ciphertext, got {len(lines)} line(s))"
            raise ValueError(msg)
        salt = base64.b64decode(lines[1])
        ciphertext = lines[2].encode()
        if password is not None:
            key, _ = derive_fernet_key_from_password(password, salt=salt)
        else:
            # fernet_key is non-None here: both-None raised above; password-only would have used the derived key
            assert fernet_key is not None  # noqa: S101
            key = fernet_key
        f = Fernet(key.encode())
        return f.decrypt(ciphertext).decode()

    if header == VAULT_HEADER_DIRECT:
        # Guard against truncated/malformed files that have only the header line.
        if len(lines) < 2:
            msg = f"Vault file is malformed (expected header + ciphertext, got {len(lines)} line(s))"
            raise ValueError(msg)
        ciphertext = lines[1].encode()
        if fernet_key is None:
            msg = "Direct Fernet key required to decrypt this file (not password-derived)"
            raise ValueError(msg)
        f = Fernet(fernet_key.encode())
        return f.decrypt(ciphertext).decode()

    msg = f"Unknown vault header: {header}"
    raise ValueError(msg)


def is_encrypted(content: str) -> bool:
    return content.startswith(VAULT_HEADER_PREFIX)
