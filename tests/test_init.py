"""Tests for ``domovoy init`` — interactive first-run scaffolding."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from domovoy.cli_init import (
    InitError,
    InitOptions,
    _build_config_yml,
    _system_timezone,
    defaults_init_options,
    scaffold_project,
    validate_timezone,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _scaffold_defaults(tmp_path: Path, **overrides: object) -> InitOptions:
    """Scaffold a project with defaults into *tmp_path* and return the opts."""
    opts = defaults_init_options(tmp_path)
    for key, value in overrides.items():
        object.__setattr__(opts, key, value)
    scaffold_project(opts)
    return opts


# ---------------------------------------------------------------------------
# validate_timezone
# ---------------------------------------------------------------------------


def test_validate_timezone_valid():
    assert validate_timezone("America/New_York") is True
    assert validate_timezone("UTC") is True
    assert validate_timezone("Europe/London") is True
    assert validate_timezone("Asia/Tokyo") is True


def test_validate_timezone_invalid():
    assert validate_timezone("Not/A/Timezone") is False
    assert validate_timezone("") is False
    assert validate_timezone("America/Bogus_City") is False


# ---------------------------------------------------------------------------
# _system_timezone
# ---------------------------------------------------------------------------


def test_system_timezone_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TZ", "Europe/Berlin")
    result = _system_timezone()
    assert result == "Europe/Berlin"


def test_system_timezone_no_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("TZ", raising=False)
    # Should return something non-empty and not crash
    result = _system_timezone()
    assert isinstance(result, str)
    assert result  # non-empty


# ---------------------------------------------------------------------------
# scaffold_project — file layout
# ---------------------------------------------------------------------------


def test_scaffold_defaults_creates_expected_files(tmp_path: Path):
    opts = defaults_init_options(tmp_path)
    scaffold_project(opts)

    assert (tmp_path / "config.yml").exists()
    assert (tmp_path / ".gitignore").exists()
    apps_dir = tmp_path / opts.app_path
    assert apps_dir.is_dir()
    hello = apps_dir / f"hello{opts.app_suffix}.py"
    assert hello.exists()


def test_scaffold_creates_expected_file_list(tmp_path: Path):
    opts = defaults_init_options(tmp_path)
    scaffold_project(opts)

    # created_files should include at least config.yml, .gitignore, hello app
    paths = {f.name for f in opts.created_files}
    assert "config.yml" in paths
    assert ".gitignore" in paths
    assert f"hello{opts.app_suffix}.py" in paths


def test_scaffold_config_yml_content(tmp_path: Path):
    opts = InitOptions(
        target_dir=tmp_path,
        timezone="America/Chicago",
        app_path="automations",
        app_suffix="_automations",
        install_pip_dependencies=False,
    )
    scaffold_project(opts)

    config_text = (tmp_path / "config.yml").read_text()
    assert "app_suffix: _automations" in config_text
    assert "app_path: automations" in config_text
    assert "timezone: America/Chicago" in config_text
    assert "install_pip_dependencies: false" in config_text


def test_scaffold_config_yml_with_hass(tmp_path: Path):
    opts = InitOptions(
        target_dir=tmp_path,
        timezone="UTC",
        hass_url="ws://ha.local:8123",
        hass_access_token="mytoken",
    )
    scaffold_project(opts)

    config_text = (tmp_path / "config.yml").read_text()
    assert "hass_url: ws://ha.local:8123" in config_text
    assert "hass_access_token: mytoken" in config_text


def test_scaffold_config_yml_without_hass(tmp_path: Path):
    opts = defaults_init_options(tmp_path)
    scaffold_project(opts)

    config_text = (tmp_path / "config.yml").read_text()
    assert "hass_url" not in config_text
    assert "hass_access_token" not in config_text


def test_scaffold_config_yml_with_webapi_token(tmp_path: Path):
    opts = InitOptions(
        target_dir=tmp_path,
        timezone="UTC",
        webapi_auth_token="supersecret",
    )
    scaffold_project(opts)

    config_text = (tmp_path / "config.yml").read_text()
    assert "webapi:" in config_text
    assert "auth_token: supersecret" in config_text


def test_scaffold_gitignore_content(tmp_path: Path):
    opts = defaults_init_options(tmp_path)
    scaffold_project(opts)

    gitignore = (tmp_path / ".gitignore").read_text()
    assert ".vault_pass" in gitignore
    assert "secrets.yml" in gitignore


def test_scaffold_hello_app_content(tmp_path: Path):
    opts = defaults_init_options(tmp_path)
    scaffold_project(opts)

    hello = (tmp_path / opts.app_path / f"hello{opts.app_suffix}.py").read_text()
    assert "HelloWorldApp" in hello
    assert "register_app" in hello
    assert "hello_world" in hello


# ---------------------------------------------------------------------------
# scaffold_project — vault setup
# ---------------------------------------------------------------------------


def test_scaffold_vault_creates_secrets_yml(tmp_path: Path):
    opts = InitOptions(
        target_dir=tmp_path,
        timezone="UTC",
        setup_vault=True,
        vault_password_file=".vault_pass",
    )
    scaffold_project(opts)

    secrets_file = tmp_path / "secrets.yml"
    assert secrets_file.exists()
    content = secrets_file.read_text()
    assert "secrets" in content.lower() or "#" in content  # it's a comment-only template


def test_scaffold_vault_creates_password_file(tmp_path: Path):
    opts = InitOptions(
        target_dir=tmp_path,
        timezone="UTC",
        setup_vault=True,
        vault_password_file=".vault_pass",
    )
    scaffold_project(opts)

    vault_pass = tmp_path / ".vault_pass"
    assert vault_pass.exists()
    content = vault_pass.read_text().strip()
    # Should be a non-empty random-looking string
    assert len(content) > 10


def test_scaffold_vault_password_file_permissions(tmp_path: Path):
    opts = InitOptions(
        target_dir=tmp_path,
        timezone="UTC",
        setup_vault=True,
        vault_password_file=".vault_pass",
    )
    scaffold_project(opts)

    vault_pass = tmp_path / ".vault_pass"
    mode = vault_pass.stat().st_mode & 0o777
    assert mode == 0o600, f"Expected 0o600, got {oct(mode)}"


def test_scaffold_vault_config_yml_wiring(tmp_path: Path):
    opts = InitOptions(
        target_dir=tmp_path,
        timezone="UTC",
        setup_vault=True,
        vault_password_file=".my_vault_pass",
    )
    scaffold_project(opts)

    config_text = (tmp_path / "config.yml").read_text()
    assert "secrets:" in config_text
    assert "file: ./secrets.yml" in config_text
    assert "vault_password_file: ./.my_vault_pass" in config_text


def test_scaffold_no_vault_by_default(tmp_path: Path):
    opts = defaults_init_options(tmp_path)
    scaffold_project(opts)

    assert not (tmp_path / "secrets.yml").exists()
    assert not (tmp_path / ".vault_pass").exists()
    config_text = (tmp_path / "config.yml").read_text()
    assert "secrets:" not in config_text


# ---------------------------------------------------------------------------
# scaffold_project — non-empty directory guard
# ---------------------------------------------------------------------------


def test_scaffold_refuses_non_empty_dir(tmp_path: Path):
    (tmp_path / "existing_file.txt").write_text("hello")
    opts = defaults_init_options(tmp_path)

    with pytest.raises(InitError, match="not empty"):
        scaffold_project(opts, force=False)


def test_scaffold_force_allows_non_empty_dir(tmp_path: Path):
    (tmp_path / "existing_file.txt").write_text("hello")
    opts = defaults_init_options(tmp_path)
    # Should not raise
    scaffold_project(opts, force=True)
    assert (tmp_path / "config.yml").exists()


def test_scaffold_empty_dir_succeeds_without_force(tmp_path: Path):
    opts = defaults_init_options(tmp_path)
    scaffold_project(opts, force=False)  # Should not raise
    assert (tmp_path / "config.yml").exists()


def test_scaffold_git_dir_ignored_in_emptiness_check(tmp_path: Path):
    """A directory containing only .git should not trigger the non-empty guard."""
    (tmp_path / ".git").mkdir()
    opts = defaults_init_options(tmp_path)
    scaffold_project(opts, force=False)  # Should not raise
    assert (tmp_path / "config.yml").exists()


# ---------------------------------------------------------------------------
# scaffold_project — timezone validation
# ---------------------------------------------------------------------------


def test_scaffold_invalid_timezone_raises(tmp_path: Path):
    opts = InitOptions(target_dir=tmp_path, timezone="Not/A/Real/Zone")
    with pytest.raises(InitError, match="Invalid timezone"):
        scaffold_project(opts)


def test_scaffold_valid_timezone_accepted(tmp_path: Path):
    opts = InitOptions(target_dir=tmp_path, timezone="Asia/Tokyo")
    scaffold_project(opts)
    config_text = (tmp_path / "config.yml").read_text()
    assert "timezone: Asia/Tokyo" in config_text


# ---------------------------------------------------------------------------
# _build_config_yml
# ---------------------------------------------------------------------------


def test_build_config_yml_minimal(tmp_path: Path):
    opts = InitOptions(target_dir=tmp_path, timezone="UTC")
    result = _build_config_yml(opts)
    assert "app_suffix: _apps" in result
    assert "app_path: apps" in result
    assert "timezone: UTC" in result
    assert "install_pip_dependencies: true" in result
    # No optional sections
    assert "hass_url" not in result
    assert "webapi:" not in result
    assert "secrets:" not in result


def test_build_config_yml_all_options(tmp_path: Path):
    opts = InitOptions(
        target_dir=tmp_path,
        timezone="America/Los_Angeles",
        hass_url="ws://ha.example.com:8123",
        hass_access_token="my-token",
        webapi_auth_token="web-secret",
        setup_vault=True,
        vault_password_file=".vault_pass",
    )
    result = _build_config_yml(opts)
    assert "hass_url: ws://ha.example.com:8123" in result
    assert "hass_access_token: my-token" in result
    assert "webapi:" in result
    assert "auth_token: web-secret" in result
    assert "secrets:" in result
    assert "file: ./secrets.yml" in result
    assert "vault_password_file: ./.vault_pass" in result


# ---------------------------------------------------------------------------
# defaults_init_options
# ---------------------------------------------------------------------------


def test_defaults_init_options_timezone_valid(tmp_path: Path):
    opts = defaults_init_options(tmp_path)
    assert validate_timezone(opts.timezone)


def test_defaults_init_options_no_hass(tmp_path: Path):
    opts = defaults_init_options(tmp_path)
    assert opts.hass_url is None
    assert opts.hass_access_token is None


def test_defaults_init_options_no_vault(tmp_path: Path):
    opts = defaults_init_options(tmp_path)
    assert opts.setup_vault is False


def test_defaults_init_options_no_webapi_token(tmp_path: Path):
    opts = defaults_init_options(tmp_path)
    assert opts.webapi_auth_token is None


# ---------------------------------------------------------------------------
# Generated project passes domovoy validate (KEY acceptance test)
# ---------------------------------------------------------------------------


def test_generated_project_passes_validate(tmp_path: Path):
    """A project scaffolded with --defaults must pass ``domovoy validate`` cleanly.

    In other words, init must produce a runnable minimal project.
    """
    from domovoy.core.validate import validate

    opts = defaults_init_options(tmp_path)
    scaffold_project(opts)

    config_file = str(tmp_path / "config.yml")
    result = validate(config_file, [])

    # Zero error-severity findings is the requirement
    error_msgs = [f"{f.code}: {f.message}" for f in result.errors]
    assert result.errors == [], f"Validate found errors: {error_msgs}"

    # Additionally, the hello-world app should have been collected cleanly
    assert len(result.app_names) >= 1, "Expected at least one app to be collected"
    assert "hello_world" in result.app_names


# ---------------------------------------------------------------------------
# CLI integration — subprocess
# ---------------------------------------------------------------------------


def test_cli_init_help():
    result = subprocess.run(
        [sys.executable, "-m", "domovoy.cli", "init", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "--defaults" in result.stdout
    assert "--force" in result.stdout


def test_cli_init_defaults_creates_project(tmp_path: Path):
    result = subprocess.run(
        [sys.executable, "-m", "domovoy.cli", "init", str(tmp_path), "--defaults"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stderr: {result.stderr}\nstdout: {result.stdout}"
    assert (tmp_path / "config.yml").exists()
    assert (tmp_path / ".gitignore").exists()
    assert "Project created successfully" in result.stdout


def test_cli_init_defaults_non_empty_dir_fails(tmp_path: Path):
    (tmp_path / "some_file.txt").write_text("existing")
    result = subprocess.run(
        [sys.executable, "-m", "domovoy.cli", "init", str(tmp_path), "--defaults"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "not empty" in result.stdout or "not empty" in result.stderr


def test_cli_init_defaults_force_overwrites(tmp_path: Path):
    (tmp_path / "some_file.txt").write_text("existing")
    result = subprocess.run(
        [sys.executable, "-m", "domovoy.cli", "init", str(tmp_path), "--defaults", "--force"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert (tmp_path / "config.yml").exists()


def test_cli_init_creates_current_dir_by_default(tmp_path: Path):
    """When no dir argument is given, init uses CWD."""
    result = subprocess.run(
        [sys.executable, "-m", "domovoy.cli", "init", "--defaults"],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(tmp_path),
    )
    assert result.returncode == 0
    assert (tmp_path / "config.yml").exists()


# ---------------------------------------------------------------------------
# Interactive prompting (mocking stdin)
# ---------------------------------------------------------------------------


def test_prompt_init_options_uses_defaults_on_empty_input(tmp_path: Path):
    """When the user presses Enter for everything, defaults are selected."""
    from domovoy.cli_init import prompt_init_options

    # Simulate all-empty responses (Enter for each prompt)
    responses = [
        "",  # timezone → system default
        "",  # app_path → apps
        "",  # app_suffix → _apps
        "",  # install_pip → Y (default yes)
        "n",  # configure HA? → no
        "n",  # webapi token? → no
        "n",  # vault? → no
    ]
    with patch("builtins.input", side_effect=responses):
        opts = prompt_init_options(tmp_path)

    assert opts.app_path == "apps"
    assert opts.app_suffix == "_apps"
    assert opts.install_pip_dependencies is True
    assert opts.hass_url is None
    assert opts.setup_vault is False


def test_prompt_init_options_eof_falls_back_to_defaults(tmp_path: Path):
    """EOFError on first input falls back to all defaults (non-interactive pipe)."""
    from domovoy.cli_init import prompt_init_options

    with patch("builtins.input", side_effect=EOFError):
        opts = prompt_init_options(tmp_path)

    # Should not raise; should have sane defaults
    assert opts.app_path == "apps"
    assert validate_timezone(opts.timezone)


def test_prompt_init_options_invalid_timezone_retries(tmp_path: Path):
    """An invalid timezone causes a re-prompt; a second valid entry is accepted."""
    from domovoy.cli_init import prompt_init_options

    responses = [
        "Not/A/Zone",  # invalid tz
        "UTC",  # valid tz on retry
        "",  # app_path
        "",  # app_suffix
        "",  # pip deps
        "n",  # HA
        "n",  # webapi
        "n",  # vault
    ]
    with patch("builtins.input", side_effect=responses):
        opts = prompt_init_options(tmp_path)

    assert opts.timezone == "UTC"


def test_prompt_init_options_with_ha(tmp_path: Path):
    """User entering HA details populates the options correctly."""
    from domovoy.cli_init import prompt_init_options

    responses = [
        "America/New_York",  # tz
        "apps",  # app_path
        "_apps",  # suffix
        "y",  # pip deps
        "y",  # HA yes
        "ws://ha.local:8123",  # HA URL
        "mytoken123",  # HA token
        "n",  # webapi
        "n",  # vault
    ]
    with patch("builtins.input", side_effect=responses):
        opts = prompt_init_options(tmp_path)

    assert opts.hass_url == "ws://ha.local:8123"
    assert opts.hass_access_token == "mytoken123"


def test_prompt_init_options_vault_setup(tmp_path: Path):
    """User opting into vault gets vault_password_file set."""
    from domovoy.cli_init import prompt_init_options

    responses = [
        "UTC",  # tz
        "apps",  # app_path
        "_apps",  # suffix
        "y",  # pip
        "n",  # HA
        "n",  # webapi
        "y",  # vault
        ".vault_pass",  # vault password file
    ]
    with patch("builtins.input", side_effect=responses):
        opts = prompt_init_options(tmp_path)

    assert opts.setup_vault is True
    assert opts.vault_password_file == ".vault_pass"


# ---------------------------------------------------------------------------
# run_init integration
# ---------------------------------------------------------------------------


def test_run_init_defaults_returns_0(tmp_path: Path):
    from domovoy.cli_init import run_init

    code = run_init(tmp_path, defaults=True, force=False)
    assert code == 0


def test_run_init_non_empty_returns_1(tmp_path: Path):
    from domovoy.cli_init import run_init

    (tmp_path / "existing.txt").write_text("hi")
    code = run_init(tmp_path, defaults=True, force=False)
    assert code == 1


def test_run_init_force_non_empty_returns_0(tmp_path: Path):
    from domovoy.cli_init import run_init

    (tmp_path / "existing.txt").write_text("hi")
    code = run_init(tmp_path, defaults=True, force=True)
    assert code == 0
    assert (tmp_path / "config.yml").exists()
