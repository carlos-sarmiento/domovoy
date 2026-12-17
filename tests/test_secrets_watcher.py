import time

from domovoy.core.services.secrets.vault import SecretsVault
from domovoy.core.services.secrets.watcher import SecretsFileWatcher

_POLL_INTERVAL = 0.05  # seconds between polls
_POLL_TIMEOUT = 5.0    # maximum wait — covers slow CI and 0.5 s debounce


def _wait_for_vault_value(vault: SecretsVault, key: str, expected: str) -> bool:
    """Poll until the vault returns *expected* for *key* or the deadline passes."""
    deadline = time.monotonic() + _POLL_TIMEOUT
    while time.monotonic() < deadline:
        if vault.get(key) == expected:
            return True
        time.sleep(_POLL_INTERVAL)
    return False


class TestSecretsFileWatcher:
    def test_detects_file_change(self, tmp_path):
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: original")

        vault = SecretsVault(str(secrets_file))
        vault.load()
        assert vault.get("key") == "original"

        watcher = SecretsFileWatcher(str(secrets_file), vault)
        watcher.start()
        try:
            secrets_file.write_text("key: updated")
            # Poll for the vault reload instead of a fixed sleep.
            # The watcher has a 0.5 s debounce; polling at 50 ms intervals
            # with a 5 s deadline is both faster on success and more robust
            # under CI load than a fixed 1.5 s wall-clock wait.
            assert _wait_for_vault_value(vault, "key", "updated"), (
                "Vault did not reflect updated value within the timeout"
            )
        finally:
            watcher.stop()

    def test_start_stop_lifecycle(self, tmp_path):
        secrets_file = tmp_path / "secrets.yml"
        secrets_file.write_text("key: value")
        vault = SecretsVault(str(secrets_file))
        vault.load()

        watcher = SecretsFileWatcher(str(secrets_file), vault)
        watcher.start()
        watcher.stop()
        # Should not raise
