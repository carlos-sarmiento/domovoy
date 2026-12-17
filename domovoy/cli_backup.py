"""Offline backup/restore of Domovoy operational state.

``domovoy backup`` bundles the operational state of a deployment into a single
self-describing ``tar.gz``:

- ``config.yml`` (the file passed via ``--config``)
- the secrets file from ``secrets.file`` — **only when it is encrypted**
  (``$DOMOVOY_VAULT`` header); a plaintext secrets file is skipped with a
  warning so secret material never lands in an archive
- the storage SQLite database from ``storage.database_path``

Never included, by design:

- ``.vault_pass`` / any vault password file — the decryption key must travel
  out-of-band
- plaintext secrets in any form

``domovoy restore`` unpacks an archive into a target directory. It validates
the embedded manifest, refuses path traversal, refuses to overwrite existing
files unless ``--force`` is given, and supports ``--dry-run`` to preview.

Both commands are fully offline: no engine, no Home Assistant, no network.
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path

import yaml

from domovoy.core.services.secrets.crypto import is_encrypted

MANIFEST_NAME = "BACKUP_MANIFEST.json"
MANIFEST_FORMAT_VERSION = 1

_RESTORE_NOTES = (
    "This archive contains config, ENCRYPTED secrets (if configured), and the "
    "storage database. It never contains vault password files or plaintext "
    "secrets. After restoring, provide the vault password/key out-of-band "
    "(.vault_pass file or DOMOVOY_VAULT_KEY env var) before running Domovoy."
)


class BackupError(Exception):
    """Raised for any backup/restore failure that should surface as a clean CLI error."""


@dataclass(kw_only=True)
class BackupMember:
    """One file included in (or excluded from) a backup archive."""

    arcname: str
    source_path: str
    size: int = 0
    sha256: str = ""


@dataclass(kw_only=True)
class BackupManifest:
    """Self-describing metadata embedded in every backup archive."""

    format_version: int = MANIFEST_FORMAT_VERSION
    domovoy_version: str = "unknown"
    created_at: str = ""
    included: list[BackupMember] = field(default_factory=list)
    excluded: list[dict[str, str]] = field(default_factory=list)
    notes: str = _RESTORE_NOTES

    def to_json(self) -> str:
        data = {
            "format_version": self.format_version,
            "domovoy_version": self.domovoy_version,
            "created_at": self.created_at,
            "included": [
                {
                    "arcname": m.arcname,
                    "source_path": m.source_path,
                    "size": m.size,
                    "sha256": m.sha256,
                }
                for m in self.included
            ],
            "excluded": self.excluded,
            "notes": self.notes,
        }
        return json.dumps(data, indent=2)

    @classmethod
    def from_json(cls, raw: str) -> BackupManifest:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            msg = f"Backup manifest is not valid JSON: {exc}"
            raise BackupError(msg) from exc

        if not isinstance(data, dict):
            msg = "Backup manifest must be a JSON object"
            raise BackupError(msg)

        fmt = data.get("format_version")
        if not isinstance(fmt, int) or fmt < 1:
            msg = "Backup manifest is missing a valid format_version"
            raise BackupError(msg)
        if fmt > MANIFEST_FORMAT_VERSION:
            msg = (
                f"Backup manifest format_version {fmt} is newer than this Domovoy "
                f"supports ({MANIFEST_FORMAT_VERSION}); upgrade Domovoy to restore it"
            )
            raise BackupError(msg)

        included_raw = data.get("included")
        if not isinstance(included_raw, list):
            msg = "Backup manifest is missing the 'included' file list"
            raise BackupError(msg)

        included: list[BackupMember] = []
        for entry in included_raw:
            if not isinstance(entry, dict) or not isinstance(entry.get("arcname"), str):
                msg = "Backup manifest has a malformed 'included' entry"
                raise BackupError(msg)
            included.append(
                BackupMember(
                    arcname=entry["arcname"],
                    source_path=str(entry.get("source_path", "")),
                    size=int(entry.get("size", 0)),
                    sha256=str(entry.get("sha256", "")),
                ),
            )

        excluded_raw = data.get("excluded")
        excluded = [e for e in excluded_raw if isinstance(e, dict)] if isinstance(excluded_raw, list) else []

        return cls(
            format_version=fmt,
            domovoy_version=str(data.get("domovoy_version", "unknown")),
            created_at=str(data.get("created_at", "")),
            included=included,
            excluded=excluded,
            notes=str(data.get("notes", "")),
        )


def _domovoy_version() -> str:
    try:
        return _pkg_version("domovoy")
    except PackageNotFoundError:
        return "unknown"


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_backup_paths_from_config(config_path: Path) -> tuple[Path | None, Path | None]:
    """Read secrets.file and storage.database_path from a Domovoy config file.

    Uses ``yaml.safe_load`` (the same approach as ``cli_secrets._resolve_from_config``)
    rather than the full pyserde config renderer so a partially-invalid config can
    still be backed up. Relative paths are resolved against the config's directory.

    Returns ``(secrets_file, storage_db)``; either may be ``None`` when absent.
    """
    try:
        data = yaml.safe_load(config_path.read_text())
    except yaml.YAMLError, OSError:
        return None, None

    if not isinstance(data, dict):
        return None, None

    base = config_path.resolve().parent

    def _resolve(section: str, key: str) -> Path | None:
        cfg = data.get(section)
        if not isinstance(cfg, dict):
            return None
        raw = cfg.get(key)
        if not isinstance(raw, str) or not raw:
            return None
        p = Path(raw)
        return p if p.is_absolute() else (base / p)

    return _resolve("secrets", "file"), _resolve("storage", "database_path")


def create_backup(
    config_path: Path,
    output_path: Path,
    *,
    secrets_path: Path | None = None,
    storage_db_path: Path | None = None,
) -> BackupManifest:
    """Create a ``tar.gz`` backup archive of operational state.

    Args:
        config_path: Path to ``config.yml`` (required; must exist).
        output_path: Where the archive is written.
        secrets_path: Optional secrets file. Included ONLY when encrypted
            (``$DOMOVOY_VAULT`` header); plaintext is skipped and recorded in the
            manifest's ``excluded`` list.
        storage_db_path: Optional storage SQLite database. Missing file is
            reported but does not fail the backup.

    Returns:
        The manifest that was embedded into the archive.

    Raises:
        BackupError: When the config file is missing or the archive cannot be written.

    """
    if not config_path.is_file():
        msg = f"Config file not found: {config_path}"
        raise BackupError(msg)

    members: list[tuple[Path, str]] = [(config_path, "config.yml")]
    excluded: list[dict[str, str]] = [
        {
            "pattern": ".vault_pass / vault password files",
            "reason": "vault passwords are never backed up; transfer them out-of-band",
        },
        {
            "pattern": "plaintext secrets",
            "reason": "only encrypted secrets files are bundled",
        },
    ]

    if secrets_path is not None:
        if not secrets_path.is_file():
            excluded.append(
                {
                    "pattern": str(secrets_path),
                    "reason": "configured secrets file does not exist",
                },
            )
        else:
            try:
                encrypted = is_encrypted(secrets_path.read_text())
            except OSError, UnicodeDecodeError:
                encrypted = False
            if encrypted:
                members.append((secrets_path, f"secrets/{secrets_path.name}"))
            else:
                excluded.append(
                    {
                        "pattern": str(secrets_path),
                        "reason": (
                            "secrets file is NOT encrypted; refusing to bundle plaintext "
                            "secrets — run 'domovoy secrets encrypt' first"
                        ),
                    },
                )

    if storage_db_path is not None:
        if storage_db_path.is_file():
            members.append((storage_db_path, f"storage/{storage_db_path.name}"))
        else:
            excluded.append(
                {
                    "pattern": str(storage_db_path),
                    "reason": "configured storage database does not exist (nothing persisted yet)",
                },
            )

    manifest = BackupManifest(
        domovoy_version=_domovoy_version(),
        created_at=datetime.now(tz=UTC).isoformat(),
        included=[
            BackupMember(
                arcname=arcname,
                source_path=str(source.resolve()),
                size=source.stat().st_size,
                sha256=_sha256_of(source),
            )
            for source, arcname in members
        ],
        excluded=excluded,
    )

    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(output_path, "w:gz") as tar:
            manifest_bytes = manifest.to_json().encode()
            info = tarfile.TarInfo(name=MANIFEST_NAME)
            info.size = len(manifest_bytes)
            info.mtime = int(datetime.now(tz=UTC).timestamp())
            info.mode = 0o600
            tar.addfile(info, io.BytesIO(manifest_bytes))

            for source, arcname in members:
                tar.add(source, arcname=arcname, recursive=False)
    except OSError as exc:
        msg = f"Cannot write backup archive {output_path}: {exc}"
        raise BackupError(msg) from exc

    return manifest


def _read_manifest(tar: tarfile.TarFile) -> BackupManifest:
    try:
        member = tar.getmember(MANIFEST_NAME)
    except KeyError:
        msg = f"Archive has no {MANIFEST_NAME}; not a Domovoy backup (or corrupted)"
        raise BackupError(msg) from None

    fh = tar.extractfile(member)
    if fh is None:
        msg = f"Cannot read {MANIFEST_NAME} from archive"
        raise BackupError(msg)
    return BackupManifest.from_json(fh.read().decode("utf-8", errors="replace"))


def _validate_member_path(name: str, target_dir: Path) -> Path:
    """Reject absolute paths and traversal; return the resolved extraction path."""
    if name.startswith(("/", "\\")) or (len(name) > 1 and name[1] == ":"):
        msg = f"Archive member has an absolute path (path traversal refused): {name}"
        raise BackupError(msg)

    candidate = (target_dir / name).resolve()
    root = target_dir.resolve()
    if candidate != root and root not in candidate.parents:
        msg = f"Archive member escapes the target directory (path traversal refused): {name}"
        raise BackupError(msg)
    return candidate


def restore_backup(
    backup_path: Path,
    target_dir: Path,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> tuple[BackupManifest, list[str]]:
    """Restore a backup archive into ``target_dir``.

    Validation before any file is written:

    - the archive must be a readable ``tar.gz`` containing ``BACKUP_MANIFEST.json``
    - the manifest must parse and have a supported ``format_version``
    - every member path must stay inside ``target_dir`` (no traversal, no
      absolute paths); only regular files and directories are extracted
    - without ``force``, no existing file may be overwritten — conflicts are
      collected and reported all at once

    Args:
        backup_path: The ``tar.gz`` created by :func:`create_backup`.
        target_dir: Directory to restore into (created if missing).
        force: Overwrite existing files.
        dry_run: Validate and report what would be written without writing.

    Returns:
        ``(manifest, restored_paths)`` where ``restored_paths`` are the archive
        member names that were (or, under ``dry_run``, would be) written.

    Raises:
        BackupError: On a missing/corrupted archive, bad manifest, path
            traversal, or (without ``force``) existing-file conflicts.

    """
    if not backup_path.is_file():
        msg = f"Backup file not found: {backup_path}"
        raise BackupError(msg)

    try:
        tar = tarfile.open(backup_path, "r:gz")  # noqa: SIM115 - closed in finally below
    except (tarfile.TarError, OSError, EOFError) as exc:
        msg = f"Not a readable tar.gz archive: {backup_path} ({exc})"
        raise BackupError(msg) from exc

    try:
        try:
            all_members = tar.getmembers()
        except (tarfile.TarError, EOFError, OSError) as exc:
            msg = f"Backup archive is corrupted or truncated: {backup_path} ({exc})"
            raise BackupError(msg) from exc

        manifest = _read_manifest(tar)

        file_members: list[tarfile.TarInfo] = []
        dir_members: list[tarfile.TarInfo] = []
        for member in all_members:
            if member.name == MANIFEST_NAME:
                continue
            _validate_member_path(member.name, target_dir)
            if member.isdir():
                dir_members.append(member)
            elif member.isfile():
                file_members.append(member)
            else:
                # Symlinks, hardlinks, devices, FIFOs: never legitimate in a
                # Domovoy backup and a classic extraction attack vector.
                msg = f"Archive member has an unsupported type (refused): {member.name}"
                raise BackupError(msg)

        conflicts = [m.name for m in file_members if (target_dir / m.name).exists()]
        if conflicts and not force:
            listing = ", ".join(sorted(conflicts))
            msg = f"Refusing to overwrite existing files (use --force): {listing}"
            raise BackupError(msg)

        restored = [m.name for m in file_members]
        if dry_run:
            return manifest, restored

        target_dir.mkdir(parents=True, exist_ok=True)
        for member in dir_members:
            _validate_member_path(member.name, target_dir).mkdir(parents=True, exist_ok=True)
        for member in file_members:
            dest = _validate_member_path(member.name, target_dir)
            dest.parent.mkdir(parents=True, exist_ok=True)
            fh = tar.extractfile(member)
            if fh is None:  # pragma: no cover - isfile() members are always extractable
                msg = f"Cannot read archive member: {member.name}"
                raise BackupError(msg)
            dest.write_bytes(fh.read())
            dest.chmod(member.mode & 0o777 or 0o600)
    finally:
        tar.close()

    return manifest, restored


def default_backup_filename(now: datetime | None = None) -> str:
    """Return the default archive name: ``domovoy-backup-YYYYMMDD-HHMMSS.tar.gz``."""
    stamp = (now or datetime.now(tz=UTC)).strftime("%Y%m%d-%H%M%S")
    return f"domovoy-backup-{stamp}.tar.gz"


def run_backup(config: str, out: str | None) -> int:
    """CLI entrypoint for ``domovoy backup``."""
    config_path = Path(config)
    output_path = Path(out) if out else Path(default_backup_filename())

    secrets_path, storage_db_path = resolve_backup_paths_from_config(config_path)

    try:
        manifest = create_backup(
            config_path,
            output_path,
            secrets_path=secrets_path,
            storage_db_path=storage_db_path,
        )
    except BackupError as exc:
        print(f"Backup failed: {exc}")  # noqa: T201
        return 1

    print(f"Backup created: {output_path}")  # noqa: T201
    for member in manifest.included:
        print(f"  included: {member.arcname} ({member.size} bytes)")  # noqa: T201
    for entry in manifest.excluded:
        print(f"  excluded: {entry.get('pattern', '?')} — {entry.get('reason', '')}")  # noqa: T201
    return 0


def run_restore(backup_file: str, target_dir: str, *, force: bool, dry_run: bool) -> int:
    """CLI entrypoint for ``domovoy restore``."""
    try:
        manifest, restored = restore_backup(
            Path(backup_file),
            Path(target_dir),
            force=force,
            dry_run=dry_run,
        )
    except BackupError as exc:
        print(f"Restore failed: {exc}")  # noqa: T201
        return 1

    verb = "Would restore" if dry_run else "Restored"
    print(  # noqa: T201
        f"{verb} backup from {backup_file} "
        f"(created {manifest.created_at or 'unknown'}, domovoy {manifest.domovoy_version}) "
        f"into {target_dir}",
    )
    for name in restored:
        print(f"  {name}")  # noqa: T201
    if manifest.notes:
        print(f"Notes: {manifest.notes}")  # noqa: T201
    return 0
