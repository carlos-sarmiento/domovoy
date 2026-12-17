from __future__ import annotations

import os
import shlex
import signal
import stat
import subprocess
import tempfile
from pathlib import Path

import yaml

from domovoy.core.services.secrets.crypto import (
    decrypt_data,
    encrypt_data,
    is_encrypted,
)


def _resolve_from_config(config_path: str = "config.yml") -> tuple[str | None, str | None]:
    """Read secrets.file and secrets.vault_password_file from a Domovoy config file.

    Returns (secrets_file, vault_password_file) or (None, None) if the file
    doesn't exist or has no secrets section.
    """
    p = Path(config_path)
    if not p.is_file():
        return None, None

    try:
        data = yaml.safe_load(p.read_text())
    except (yaml.YAMLError, OSError):
        return None, None

    if not isinstance(data, dict):
        return None, None

    secrets_cfg = data.get("secrets")
    if not isinstance(secrets_cfg, dict):
        return None, None

    return secrets_cfg.get("file"), secrets_cfg.get("vault_password_file")


def _resolve_key(
    *,
    fernet_key: str | None = None,
    password_file: str | None = None,
) -> tuple[str | None, str | None]:
    """Return (fernet_key, password) from provided args or env vars.

    Priority order (highest first):
      1. Explicit CLI flags: password_file (beats DOMOVOY_VAULT_KEY)
      2. Env vars: DOMOVOY_VAULT_PASSWORD_FILE / DOMOVOY_VAULT_KEY
      3. (config-level auto-discovery is handled by the caller)

    An explicit --password-file must take precedence over DOMOVOY_VAULT_KEY
    so that the user's stated intent determines which key protects the file.
    """
    # Resolve password file: explicit arg beats env var.
    pf = password_file or os.environ.get("DOMOVOY_VAULT_PASSWORD_FILE")
    if pf is not None:
        # Report a clean error instead of a raw FileNotFoundError traceback.
        try:
            password: str | None = Path(pf).read_text().strip()
        except OSError as exc:
            msg = f"Cannot read vault password file '{pf}': {exc.strerror}"
            raise ValueError(msg) from exc
        # An explicit password file was found — ignore DOMOVOY_VAULT_KEY so that
        # the explicit flag wins.
        return None, password

    # No password file anywhere; fall back to a direct Fernet key.
    resolved_key = fernet_key or os.environ.get("DOMOVOY_VAULT_KEY")
    return resolved_key, None


def _atomic_write(target: Path, content: str, *, mode: int = 0o600) -> None:
    """Write *content* to *target* atomically using a sibling temp file.

    plain Path.write_text() truncates then writes — a crash between those
    two moments destroys the only copy of the secrets file.  Writing to a temp
    file in the same directory and calling Path.replace() gives atomic semantics on
    POSIX (same filesystem, rename(2)).  The temp file is created with mode 0o600
    so the window during which it is readable is as narrow as possible.
    """
    target_dir = target.parent
    fd, tmp_name = tempfile.mkstemp(dir=target_dir, prefix=f".{target.name}.")
    tmp_path = Path(tmp_name)
    try:
        tmp_path.chmod(mode)
        with os.fdopen(fd, "w") as fh:
            fh.write(content)
        tmp_path.replace(target)
    except Exception:
        # Clean up the temp file if anything went wrong before the rename.
        tmp_path.unlink(missing_ok=True)
        raise


def encrypt_secrets_file(
    file_path: str,
    *,
    fernet_key: str | None = None,
    password_file: str | None = None,
) -> None:
    content = Path(file_path).read_text()

    if is_encrypted(content):
        msg = f"File is already encrypted: {file_path}"
        raise ValueError(msg)

    key, password = _resolve_key(fernet_key=fernet_key, password_file=password_file)

    if key is None and password is None:
        msg = "No encryption key available. Set DOMOVOY_VAULT_KEY or provide a password file."
        raise ValueError(msg)

    encrypted = encrypt_data(content, fernet_key=key, password=password)
    # Atomic write so a crash mid-write doesn't leave a truncated vault.
    existing_mode = Path(file_path).stat().st_mode & 0o777
    _atomic_write(Path(file_path), encrypted, mode=existing_mode)


def decrypt_secrets_file(
    file_path: str,
    *,
    fernet_key: str | None = None,
    password_file: str | None = None,
) -> None:
    content = Path(file_path).read_text()

    if not is_encrypted(content):
        msg = f"File is not encrypted: {file_path}"
        raise ValueError(msg)

    key, password = _resolve_key(fernet_key=fernet_key, password_file=password_file)

    if key is None and password is None:
        msg = "No decryption key available. Set DOMOVOY_VAULT_KEY or provide a password file."
        raise ValueError(msg)

    decrypted = decrypt_data(content, fernet_key=key, password=password)
    # Tighten permissions to 0o600 (owner-only) before writing plaintext,
    # and use an atomic rename so a crash can't leave a truncated file.
    _atomic_write(Path(file_path), decrypted, mode=stat.S_IRUSR | stat.S_IWUSR)


def edit_secrets_file(
    file_path: str,
    *,
    fernet_key: str | None = None,
    password_file: str | None = None,
) -> None:
    content = Path(file_path).read_text()

    if not is_encrypted(content):
        msg = f"File is not encrypted: {file_path}"
        raise ValueError(msg)

    key, password = _resolve_key(fernet_key=fernet_key, password_file=password_file)

    if key is None and password is None:
        msg = "No decryption key available. Set DOMOVOY_VAULT_KEY or provide a password file."
        raise ValueError(msg)

    decrypted = decrypt_data(content, fernet_key=key, password=password)

    # $EDITOR may contain flags (e.g. "code --wait", "vim -u NONE").
    # Split via shlex so they are passed as separate argv elements.
    editor_str = os.environ.get("EDITOR", "vi")
    editor_cmd = shlex.split(editor_str)

    # Place the temp file next to the vault file (same filesystem) so
    # that _atomic_write's rename is always on the same mount point.  The file
    # is created with mode 0o600 (owner-only read/write) by mkstemp.
    target = Path(file_path)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".yml")
    tmp_path = Path(tmp_name)

    # Register a SIGTERM handler so that an unclean shutdown still removes the
    # plaintext temp file (covers SIGTERM; SIGKILL cannot be caught).
    original_sigterm = signal.getsignal(signal.SIGTERM)

    def _cleanup_and_exit(signum: int, frame: object) -> None:  # noqa: ARG001
        tmp_path.unlink(missing_ok=True)
        signal.signal(signal.SIGTERM, original_sigterm)
        signal.raise_signal(signum)

    signal.signal(signal.SIGTERM, _cleanup_and_exit)

    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(decrypted)

        result = subprocess.run([*editor_cmd, tmp_name], check=False)

        if result.returncode != 0:
            # A non-zero exit means the editor failed or the user explicitly
            # quit without saving (e.g. :cq in vim).  Do NOT re-encrypt; instead,
            # inform the caller so the CLI can report the issue and exit non-zero.
            msg = (
                f"Editor exited with code {result.returncode}; "
                "secrets file was NOT re-encrypted. Your edits (if any) were discarded."
            )
            raise ValueError(msg)

        edited = tmp_path.read_text()

        # Validate YAML before encrypting so a syntax error surfaces
        # immediately rather than as a cryptic reload failure at runtime.
        try:
            yaml.safe_load(edited)
        except yaml.YAMLError as exc:
            msg = f"Edited file contains invalid YAML and will NOT be saved: {exc}"
            raise ValueError(msg) from exc

        encrypted = encrypt_data(edited, fernet_key=key, password=password)
        # Atomic rename so a crash during the write can't destroy the vault.
        existing_mode = target.stat().st_mode & 0o777
        _atomic_write(target, encrypted, mode=existing_mode)
    finally:
        signal.signal(signal.SIGTERM, original_sigterm)
        tmp_path.unlink(missing_ok=True)
