"""App-sync configuration, read from the environment.

Every required setting must be present; a missing one stops the supervisor
before it starts anything, so a half-configured container fails loudly.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ENV_PREFIX = "DOMOVOY_SYNC_"

_REQUIRED = ("REMOTE", "BRANCH", "SSH_KEY", "KNOWN_HOSTS", "STATE_DIR", "EVENT_WEBHOOK_URL", "EVENT_WEBHOOK_TOKEN_FILE")


class AppSyncConfigError(Exception):
    """The app-sync environment is incomplete or invalid."""


@dataclass(frozen=True)
class AppSyncConfig:
    remote: str
    branch: str
    ssh_key: Path
    known_hosts: Path
    state_dir: Path
    event_webhook_url: str
    event_webhook_token_file: Path
    repo: Path = Path("/config")
    app_dir: str = "apps"
    api_url: str = "http://127.0.0.1:8081"
    # Bearer token for the engine's GraphQL when graphql.auth_required is on.
    api_token_file: Path | None = None
    # The engine's config.yml; app-sync follows its install_pip_dependencies
    # and app_suffix. Defaults to <repo>/config.yml.
    engine_config: Path | None = None
    interval_seconds: float = 45.0

    @property
    def event_webhook_token(self) -> str:
        return self.event_webhook_token_file.read_text(encoding="utf-8").strip()

    @property
    def api_token(self) -> str | None:
        # Read on every use so a rotated token applies without a restart.
        if self.api_token_file is None:
            return None
        return self.api_token_file.read_text(encoding="utf-8").strip() or None

    @property
    def engine_config_path(self) -> Path:
        return self.engine_config or self.repo / "config.yml"


def _env_name(key: str) -> str:
    return ENV_PREFIX + key


def load_config(environ: dict[str, str] | None = None) -> AppSyncConfig:
    """Build the config from DOMOVOY_SYNC_* variables; raise on anything missing."""
    env = dict(os.environ if environ is None else environ)
    missing = [_env_name(key) for key in _REQUIRED if not env.get(_env_name(key))]
    if missing:
        msg = "app-sync needs these environment variables: " + ", ".join(missing)
        raise AppSyncConfigError(msg)

    def get(key: str, default: str) -> str:
        return env.get(_env_name(key)) or default

    try:
        interval = float(get("INTERVAL", "45"))
    except ValueError as exc:
        msg = f"{_env_name('INTERVAL')} must be a number of seconds"
        raise AppSyncConfigError(msg) from exc
    if interval <= 0:
        msg = f"{_env_name('INTERVAL')} must be positive"
        raise AppSyncConfigError(msg)

    config = AppSyncConfig(
        remote=env[_env_name("REMOTE")],
        branch=env[_env_name("BRANCH")],
        ssh_key=Path(env[_env_name("SSH_KEY")]),
        known_hosts=Path(env[_env_name("KNOWN_HOSTS")]),
        state_dir=Path(env[_env_name("STATE_DIR")]),
        event_webhook_url=env[_env_name("EVENT_WEBHOOK_URL")].rstrip("/"),
        event_webhook_token_file=Path(env[_env_name("EVENT_WEBHOOK_TOKEN_FILE")]),
        repo=Path(get("REPO", "/config")),
        app_dir=get("APP_DIR", "apps").strip("/"),
        api_url=get("API_URL", "http://127.0.0.1:8081").rstrip("/"),
        api_token_file=Path(env[_env_name("API_TOKEN_FILE")]) if env.get(_env_name("API_TOKEN_FILE")) else None,
        engine_config=Path(env[_env_name("ENGINE_CONFIG")]) if env.get(_env_name("ENGINE_CONFIG")) else None,
        interval_seconds=interval,
    )

    problems = [
        f"{_env_name(key)} {path} is not a readable file"
        for key, path in (
            ("SSH_KEY", config.ssh_key),
            ("KNOWN_HOSTS", config.known_hosts),
            ("EVENT_WEBHOOK_TOKEN_FILE", config.event_webhook_token_file),
            ("API_TOKEN_FILE", config.api_token_file),
            ("ENGINE_CONFIG", config.engine_config_path),
        )
        if path is not None and not (path.is_file() and os.access(path, os.R_OK))
    ]
    if not (config.repo / ".git").exists():
        problems.append(f"{_env_name('REPO')} {config.repo} is not a Git checkout")
    if not (config.state_dir.is_dir() and os.access(config.state_dir, os.W_OK)):
        problems.append(f"{_env_name('STATE_DIR')} {config.state_dir} is not a writable directory")
    if problems:
        raise AppSyncConfigError("; ".join(problems))
    return config
