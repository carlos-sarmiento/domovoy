# Backup and Restore

`domovoy backup` and `domovoy restore` bundle a deployment's
operational state into a single self-describing `tar.gz` and unpack it again —
for host rebuilds, migrations, and scheduled snapshots. Both commands are
fully **offline**: no running engine, no Home Assistant connection, no network.

## What Is (and Is Not) Included

| Component              | Included? | Notes                                                     |
| ---------------------- | --------- | --------------------------------------------------------- |
| `config.yml`           | Yes       | The file passed via `--config`                            |
| Secrets file           | Yes*      | Only when **encrypted** (`$DOMOVOY_VAULT` header)         |
| Storage database       | Yes       | From `storage.database_path` (SQLite; KV + time-series)   |
| `BACKUP_MANIFEST.json` | Yes       | Version, timestamp, file list with SHA-256, restore notes |
| `.vault_pass`          | **Never** | Vault passwords must travel out-of-band                   |
| Plaintext secrets      | **Never** | An unencrypted secrets file is skipped with a warning     |
| App files (`app_path`) | No        | Presumed to live in git; not operational state            |
| Generated type stubs   | No        | Regenerable with `domovoy stubs`                          |
| Log files              | No        | Not operational state                                     |

*If the configured secrets file is plaintext, the backup still succeeds — the
file is skipped and the manifest records why. Run `domovoy secrets encrypt`
first if you want secrets in the archive.

Missing optional components (no secrets configured, storage DB not created
yet) are reported in the manifest but never fail the backup.

## Creating a Backup

```bash
# Auto-named archive: domovoy-backup-<timestamp>.tar.gz in the current directory
domovoy backup

# Explicit config and output path
domovoy backup -c /etc/domovoy/config.yml --out /backups/domovoy.tar.gz
```

The secrets file and storage database paths are auto-discovered from the
config's `secrets.file` and `storage.database_path` keys (relative paths are
resolved against the config file's directory).

The command prints exactly what was included and what was excluded (and why):

```text
Backup created: domovoy-backup-20260703-103015.tar.gz
  included: config.yml (312 bytes)
  included: secrets/secrets.yml (1042 bytes)
  included: storage/domovoy.db (24576 bytes)
  excluded: .vault_pass / vault password files — vault passwords are never backed up; ...
  excluded: plaintext secrets — only encrypted secrets files are bundled
```

## Restoring

```bash
# Preview without writing anything
domovoy restore backup.tar.gz --dry-run

# Restore into a directory (created if missing); refuses to overwrite
domovoy restore backup.tar.gz --dir /srv/domovoy

# Overwrite existing files
domovoy restore backup.tar.gz --dir /srv/domovoy --force
```

Restore validates before writing a single file:

- The archive must contain a parseable `BACKUP_MANIFEST.json` with a supported
  `format_version` — corrupted or foreign archives are rejected.
- Every member path must stay inside the target directory. Absolute paths,
  `..` traversal, symlinks, and other non-regular-file members are refused.
- Without `--force`, any existing file conflict aborts the restore before
  anything is written (all conflicts are listed at once).

Restored layout mirrors the archive: `config.yml` at the root,
`secrets/<name>` for the secrets file, `storage/<name>` for the database.
Update `secrets.file` / `storage.database_path` in the restored `config.yml`
if your original layout differed.

## After a Restore: Reconnecting the Vault

Because vault passwords are never included, a restored deployment cannot
decrypt its secrets until you supply the key out-of-band:

```bash
# Option A: restore the password file from your secure store
cp /secure/location/.vault_pass /srv/domovoy/.vault_pass
chmod 600 /srv/domovoy/.vault_pass

# Option B: use the environment instead of a file
export DOMOVOY_VAULT_KEY="<base64 fernet key>"

# Verify the vault decrypts before starting the engine
cd /srv/domovoy
domovoy doctor   # the vault check confirms decryptability
```

## Inspecting an Archive

The manifest is a plain JSON file inside the archive:

```bash
tar -xzOf backup.tar.gz BACKUP_MANIFEST.json | python -m json.tool
```

It contains the Domovoy version that produced the backup, an ISO-8601
creation timestamp, the included files (with sizes and SHA-256 checksums),
the exclusions with reasons, and restore notes.

## Scheduled Backups

Both commands exit `0` on success and `1` on failure with a clean one-line
error, so they compose with cron/systemd:

```bash
# Daily 2am backup, keeping one archive per day
0 2 * * * domovoy backup -c /etc/domovoy/config.yml --out /backups/domovoy-$(date +\%F).tar.gz
```

## CLI Reference

```text
domovoy backup [-c CONFIG] [--out FILE]
  -c, --config FILE   Config file (default: config.yml)
  -o, --out FILE      Output archive (default: domovoy-backup-<timestamp>.tar.gz)

domovoy restore BACKUP_FILE [--dir DIR] [--force] [--dry-run]
  -d, --dir DIR       Target directory (default: current directory)
      --force         Overwrite existing files
      --dry-run       Validate and list what would be restored, write nothing
```

Implementation: `domovoy/cli_backup.py`; CLI wiring in `domovoy/cli.py`;
tests in `tests/test_cli_backup.py`.
