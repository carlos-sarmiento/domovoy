"""Tests for the offline backup/restore CLI commands."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from domovoy.cli_backup import (
    MANIFEST_FORMAT_VERSION,
    MANIFEST_NAME,
    BackupError,
    BackupManifest,
    create_backup,
    default_backup_filename,
    resolve_backup_paths_from_config,
    restore_backup,
    run_backup,
    run_restore,
)
from domovoy.core.services.secrets.crypto import encrypt_data, generate_fernet_key

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

CONFIG_TEXT = "app_path: apps/\napp_suffix: _apps\ntimezone: UTC\ninstall_pip_dependencies: false\n"


def _make_config(tmp_path: Path, *, secrets: bool = False, storage: bool = False) -> Path:
    lines = [CONFIG_TEXT]
    if secrets:
        lines.append("secrets:\n  file: ./secrets.yml\n  vault_password_file: ./.vault_pass\n")
    if storage:
        lines.append("storage:\n  database_path: ./storage/domovoy.db\n")
    config = tmp_path / "config.yml"
    config.write_text("".join(lines))
    return config


def _make_encrypted_secrets(tmp_path: Path) -> Path:
    key = generate_fernet_key()
    ciphertext = encrypt_data("api_key: super-secret-value\n", fernet_key=key)
    secrets = tmp_path / "secrets.yml"
    secrets.write_text(ciphertext)
    return secrets


def _archive_names(archive: Path) -> list[str]:
    with tarfile.open(archive, "r:gz") as tar:
        return tar.getnames()


def _read_manifest(archive: Path) -> dict:
    with tarfile.open(archive, "r:gz") as tar:
        fh = tar.extractfile(MANIFEST_NAME)
        assert fh is not None
        return json.loads(fh.read().decode())


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


class TestBackupManifest:
    def test_round_trip(self):
        manifest = BackupManifest(
            domovoy_version="0.14",
            created_at="2026-07-03T10:30:00+00:00",
        )
        restored = BackupManifest.from_json(manifest.to_json())
        assert restored.format_version == MANIFEST_FORMAT_VERSION
        assert restored.domovoy_version == "0.14"
        assert restored.created_at == "2026-07-03T10:30:00+00:00"
        assert restored.notes == manifest.notes

    def test_from_json_rejects_invalid_json(self):
        with pytest.raises(BackupError, match="not valid JSON"):
            BackupManifest.from_json("{nope")

    def test_from_json_rejects_non_object(self):
        with pytest.raises(BackupError, match="JSON object"):
            BackupManifest.from_json("[1, 2]")

    def test_from_json_rejects_missing_format_version(self):
        with pytest.raises(BackupError, match="format_version"):
            BackupManifest.from_json('{"included": []}')

    def test_from_json_rejects_newer_format_version(self):
        raw = json.dumps({"format_version": MANIFEST_FORMAT_VERSION + 1, "included": []})
        with pytest.raises(BackupError, match="newer than this Domovoy"):
            BackupManifest.from_json(raw)

    def test_from_json_rejects_missing_included(self):
        raw = json.dumps({"format_version": 1})
        with pytest.raises(BackupError, match="included"):
            BackupManifest.from_json(raw)

    def test_from_json_rejects_malformed_included_entry(self):
        raw = json.dumps({"format_version": 1, "included": [{"size": 3}]})
        with pytest.raises(BackupError, match="malformed"):
            BackupManifest.from_json(raw)


# ---------------------------------------------------------------------------
# Config path resolution
# ---------------------------------------------------------------------------


class TestResolveBackupPaths:
    def test_resolves_both_paths_relative_to_config(self, tmp_path):
        config = _make_config(tmp_path, secrets=True, storage=True)
        secrets, storage = resolve_backup_paths_from_config(config)
        assert secrets == tmp_path / "secrets.yml"
        assert storage == tmp_path / "storage/domovoy.db"

    def test_absolute_paths_pass_through(self, tmp_path):
        config = tmp_path / "config.yml"
        config.write_text(f"secrets:\n  file: {tmp_path}/abs-secrets.yml\nstorage:\n  database_path: /var/lib/d.db\n")
        secrets, storage = resolve_backup_paths_from_config(config)
        assert secrets == tmp_path / "abs-secrets.yml"
        assert storage == Path("/var/lib/d.db")

    def test_missing_sections_return_none(self, tmp_path):
        config = _make_config(tmp_path)
        assert resolve_backup_paths_from_config(config) == (None, None)

    def test_unparseable_yaml_returns_none(self, tmp_path):
        config = tmp_path / "config.yml"
        config.write_text("{{{{not yaml")
        assert resolve_backup_paths_from_config(config) == (None, None)


# ---------------------------------------------------------------------------
# create_backup
# ---------------------------------------------------------------------------


class TestCreateBackup:
    def test_produces_archive_with_manifest_and_config(self, tmp_path):
        config = _make_config(tmp_path)
        archive = tmp_path / "backup.tar.gz"

        manifest = create_backup(config, archive)

        assert archive.is_file()
        names = _archive_names(archive)
        assert MANIFEST_NAME in names
        assert "config.yml" in names
        assert [m.arcname for m in manifest.included] == ["config.yml"]

    def test_manifest_contents(self, tmp_path):
        config = _make_config(tmp_path)
        archive = tmp_path / "backup.tar.gz"
        create_backup(config, archive)

        data = _read_manifest(archive)
        assert data["format_version"] == MANIFEST_FORMAT_VERSION
        assert data["domovoy_version"]
        assert "T" in data["created_at"]  # ISO timestamp
        entry = data["included"][0]
        assert entry["arcname"] == "config.yml"
        assert entry["size"] == len(CONFIG_TEXT)
        assert len(entry["sha256"]) == 64
        assert "vault password" in data["notes"] or "vault" in data["notes"]

    def test_missing_config_raises(self, tmp_path):
        with pytest.raises(BackupError, match="Config file not found"):
            create_backup(tmp_path / "nope.yml", tmp_path / "backup.tar.gz")

    def test_includes_encrypted_secrets(self, tmp_path):
        config = _make_config(tmp_path, secrets=True)
        secrets = _make_encrypted_secrets(tmp_path)
        archive = tmp_path / "backup.tar.gz"

        create_backup(config, archive, secrets_path=secrets)

        assert "secrets/secrets.yml" in _archive_names(archive)

    def test_refuses_plaintext_secrets(self, tmp_path):
        config = _make_config(tmp_path, secrets=True)
        secrets = tmp_path / "secrets.yml"
        secrets.write_text("api_key: super-secret-value\n")
        archive = tmp_path / "backup.tar.gz"

        manifest = create_backup(config, archive, secrets_path=secrets)

        names = _archive_names(archive)
        assert all("secrets" not in n for n in names if n != MANIFEST_NAME)
        reasons = " ".join(e["reason"] for e in _read_manifest(archive)["excluded"])
        assert "NOT encrypted" in reasons
        assert manifest.excluded

        # The secret value must not appear anywhere in the archive bytes.
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar.getmembers():
                fh = tar.extractfile(member)
                if fh is not None:
                    assert b"super-secret-value" not in fh.read()

    def test_never_includes_vault_password_file(self, tmp_path):
        config = _make_config(tmp_path, secrets=True, storage=True)
        secrets = _make_encrypted_secrets(tmp_path)
        vault_pass = tmp_path / ".vault_pass"
        vault_pass.write_text("hunter2-vault-password")
        archive = tmp_path / "backup.tar.gz"

        manifest = create_backup(config, archive, secrets_path=secrets)

        names = _archive_names(archive)
        assert all(".vault_pass" not in n for n in names)
        # And its content never appears in any member.
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar.getmembers():
                fh = tar.extractfile(member)
                if fh is not None:
                    assert b"hunter2-vault-password" not in fh.read()
        # The exclusion is documented in the manifest.
        assert any("vault password" in e["pattern"] for e in _read_manifest(archive)["excluded"])
        assert manifest.excluded

    def test_includes_storage_db(self, tmp_path):
        config = _make_config(tmp_path, storage=True)
        db = tmp_path / "storage" / "domovoy.db"
        db.parent.mkdir()
        db.write_bytes(b"SQLite format 3\x00fake")
        archive = tmp_path / "backup.tar.gz"

        create_backup(config, archive, storage_db_path=db)

        assert "storage/domovoy.db" in _archive_names(archive)

    def test_missing_optional_components_reported_not_fatal(self, tmp_path):
        config = _make_config(tmp_path, secrets=True, storage=True)
        archive = tmp_path / "backup.tar.gz"

        manifest = create_backup(
            config,
            archive,
            secrets_path=tmp_path / "secrets.yml",  # does not exist
            storage_db_path=tmp_path / "storage/domovoy.db",  # does not exist
        )

        assert archive.is_file()
        assert [m.arcname for m in manifest.included] == ["config.yml"]
        reasons = " ".join(e["reason"] for e in manifest.excluded)
        assert "does not exist" in reasons


# ---------------------------------------------------------------------------
# restore_backup
# ---------------------------------------------------------------------------


class TestRestoreBackup:
    def _make_full_backup(self, tmp_path: Path) -> Path:
        src = tmp_path / "src"
        src.mkdir()
        config = _make_config(src, secrets=True, storage=True)
        secrets = _make_encrypted_secrets(src)
        db = src / "storage" / "domovoy.db"
        db.parent.mkdir()
        db.write_bytes(b"SQLite format 3\x00fake")
        archive = tmp_path / "backup.tar.gz"
        create_backup(config, archive, secrets_path=secrets, storage_db_path=db)
        return archive

    def test_round_trip(self, tmp_path):
        archive = self._make_full_backup(tmp_path)
        target = tmp_path / "restored"

        manifest, restored = restore_backup(archive, target)

        assert sorted(restored) == ["config.yml", "secrets/secrets.yml", "storage/domovoy.db"]
        assert (target / "config.yml").read_text() == (tmp_path / "src" / "config.yml").read_text()
        assert (target / "secrets/secrets.yml").read_text() == (tmp_path / "src" / "secrets.yml").read_text()
        assert (target / "storage/domovoy.db").read_bytes() == b"SQLite format 3\x00fake"
        assert manifest.format_version == MANIFEST_FORMAT_VERSION

    def test_refuses_overwrite_without_force(self, tmp_path):
        archive = self._make_full_backup(tmp_path)
        target = tmp_path / "restored"
        target.mkdir()
        (target / "config.yml").write_text("existing content")

        with pytest.raises(BackupError, match="--force"):
            restore_backup(archive, target)

        # Nothing was touched.
        assert (target / "config.yml").read_text() == "existing content"
        assert not (target / "secrets").exists()

    def test_force_overwrites(self, tmp_path):
        archive = self._make_full_backup(tmp_path)
        target = tmp_path / "restored"
        target.mkdir()
        (target / "config.yml").write_text("existing content")

        _, restored = restore_backup(archive, target, force=True)

        assert "config.yml" in restored
        assert (target / "config.yml").read_text() == (tmp_path / "src" / "config.yml").read_text()

    def test_dry_run_writes_nothing(self, tmp_path):
        archive = self._make_full_backup(tmp_path)
        target = tmp_path / "restored"

        manifest, restored = restore_backup(archive, target, dry_run=True)

        assert sorted(restored) == ["config.yml", "secrets/secrets.yml", "storage/domovoy.db"]
        assert not target.exists()
        assert manifest.domovoy_version

    def test_missing_archive_raises(self, tmp_path):
        with pytest.raises(BackupError, match="not found"):
            restore_backup(tmp_path / "missing.tar.gz", tmp_path / "out")

    def test_corrupted_archive_raises(self, tmp_path):
        bad = tmp_path / "corrupt.tar.gz"
        bad.write_bytes(b"this is not a tar.gz file")

        with pytest.raises(BackupError, match=r"Not a readable tar\.gz"):
            restore_backup(bad, tmp_path / "out")

    def test_truncated_archive_raises(self, tmp_path):
        archive = self._make_full_backup(tmp_path)
        data = archive.read_bytes()
        truncated = tmp_path / "truncated.tar.gz"
        truncated.write_bytes(data[: len(data) // 3])

        with pytest.raises(BackupError):
            restore_backup(truncated, tmp_path / "out")

    def test_archive_without_manifest_raises(self, tmp_path):
        payload = tmp_path / "file.txt"
        payload.write_text("hello")
        archive = tmp_path / "nomanifest.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(payload, arcname="file.txt")

        with pytest.raises(BackupError, match="not a Domovoy backup"):
            restore_backup(archive, tmp_path / "out")

    def test_archive_with_corrupt_manifest_raises(self, tmp_path):
        archive = tmp_path / "badmanifest.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            raw = b"{not json"
            info = tarfile.TarInfo(name=MANIFEST_NAME)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))

        with pytest.raises(BackupError, match="not valid JSON"):
            restore_backup(archive, tmp_path / "out")

    @pytest.mark.parametrize("evil_name", ["../escape.txt", "a/../../escape.txt", "/etc/evil.txt"])
    def test_path_traversal_refused(self, tmp_path, evil_name):
        manifest = BackupManifest(domovoy_version="0.14", created_at="now")
        archive = tmp_path / "evil.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            raw = manifest.to_json().encode()
            info = tarfile.TarInfo(name=MANIFEST_NAME)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
            evil = tarfile.TarInfo(name=evil_name)
            evil.size = 4
            tar.addfile(evil, io.BytesIO(b"evil"))

        target = tmp_path / "out"
        with pytest.raises(BackupError, match="traversal"):
            restore_backup(archive, target)
        assert not (tmp_path / "escape.txt").exists()

    def test_symlink_member_refused(self, tmp_path):
        manifest = BackupManifest(domovoy_version="0.14", created_at="now")
        archive = tmp_path / "symlink.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            raw = manifest.to_json().encode()
            info = tarfile.TarInfo(name=MANIFEST_NAME)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
            link = tarfile.TarInfo(name="link")
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/passwd"
            tar.addfile(link)

        with pytest.raises(BackupError, match="unsupported type"):
            restore_backup(archive, tmp_path / "out")


# ---------------------------------------------------------------------------
# CLI entrypoints (run_backup / run_restore + argparse wiring)
# ---------------------------------------------------------------------------


class TestCliEntrypoints:
    def test_run_backup_auto_discovers_secrets_and_storage(self, tmp_path, capsys):
        config = _make_config(tmp_path, secrets=True, storage=True)
        _make_encrypted_secrets(tmp_path)
        db = tmp_path / "storage" / "domovoy.db"
        db.parent.mkdir()
        db.write_bytes(b"SQLite format 3\x00fake")
        out = tmp_path / "b.tar.gz"

        rc = run_backup(str(config), str(out))

        assert rc == 0
        names = _archive_names(out)
        assert {"config.yml", "secrets/secrets.yml", "storage/domovoy.db"} <= set(names)
        stdout = capsys.readouterr().out
        assert "Backup created" in stdout
        assert "vault password" in stdout  # exclusions are surfaced to the user

    def test_run_backup_missing_config_fails_cleanly(self, tmp_path, capsys):
        rc = run_backup(str(tmp_path / "nope.yml"), str(tmp_path / "b.tar.gz"))
        assert rc == 1
        assert "Backup failed" in capsys.readouterr().out

    def test_run_restore_round_trip(self, tmp_path, capsys):
        config = _make_config(tmp_path)
        archive = tmp_path / "b.tar.gz"
        create_backup(config, archive)
        target = tmp_path / "restored"

        rc = run_restore(str(archive), str(target), force=False, dry_run=False)

        assert rc == 0
        assert (target / "config.yml").is_file()
        assert "Restored backup" in capsys.readouterr().out

    def test_run_restore_conflict_fails_cleanly(self, tmp_path, capsys):
        config = _make_config(tmp_path)
        archive = tmp_path / "b.tar.gz"
        create_backup(config, archive)
        target = tmp_path / "restored"
        target.mkdir()
        (target / "config.yml").write_text("existing")

        rc = run_restore(str(archive), str(target), force=False, dry_run=False)

        assert rc == 1
        assert "--force" in capsys.readouterr().out

    def test_run_restore_dry_run(self, tmp_path, capsys):
        config = _make_config(tmp_path)
        archive = tmp_path / "b.tar.gz"
        create_backup(config, archive)
        target = tmp_path / "restored"

        rc = run_restore(str(archive), str(target), force=False, dry_run=True)

        assert rc == 0
        assert not target.exists()
        assert "Would restore" in capsys.readouterr().out

    def test_cli_main_backup_and_restore(self, tmp_path, monkeypatch):
        from domovoy.cli import main

        config = _make_config(tmp_path, secrets=True)
        _make_encrypted_secrets(tmp_path)
        out = tmp_path / "cli.tar.gz"

        assert main(["backup", "-c", str(config), "--out", str(out)]) == 0
        assert out.is_file()

        target = tmp_path / "restored"
        assert main(["restore", str(out), "--dir", str(target)]) == 0
        assert (target / "config.yml").is_file()
        assert (target / "secrets/secrets.yml").is_file()

        # Second restore without --force fails; with --force succeeds.
        assert main(["restore", str(out), "--dir", str(target)]) == 1
        assert main(["restore", str(out), "--dir", str(target), "--force"]) == 0

    def test_cli_main_backup_default_out_filename(self, tmp_path, monkeypatch):
        from domovoy.cli import main

        _make_config(tmp_path)
        monkeypatch.chdir(tmp_path)

        assert main(["backup"]) == 0
        archives = list(tmp_path.glob("domovoy-backup-*.tar.gz"))
        assert len(archives) == 1

    def test_default_backup_filename_format(self):
        from datetime import UTC, datetime

        name = default_backup_filename(datetime(2026, 7, 3, 10, 30, 15, tzinfo=UTC))
        assert name == "domovoy-backup-20260703-103015.tar.gz"
