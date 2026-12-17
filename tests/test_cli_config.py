"""Tests for domovoy config print command."""

from __future__ import annotations

import json
from pathlib import Path
from textwrap import dedent

import pytest

from domovoy.cli_config import run_config_print
from domovoy.core.services.secrets.secret_ref import SecretRef


@pytest.fixture
def minimal_config_file(tmp_path: Path) -> Path:
    """Create a minimal valid config file."""
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        dedent("""
            app_suffix: _apps
            timezone: America/New_York
            app_path: ./apps
            install_pip_dependencies: false
        """).strip()
    )
    return config_path


@pytest.fixture
def config_with_secrets(tmp_path: Path) -> Path:
    """Create a config file with secret-like fields."""
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        dedent("""
            app_suffix: _apps
            timezone: UTC
            app_path: ./apps
            install_pip_dependencies: false
            hass_access_token: "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
            hass_url: "ws://localhost:8123/api/websocket"
            webapi:
              port: 8081
              address: "127.0.0.1"
              auth_token: "my-super-secret-token"
        """).strip()
    )
    return config_path


@pytest.fixture
def config_with_webapi(tmp_path: Path) -> Path:
    """Create a config file with webapi configuration."""
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        dedent("""
            app_suffix: _apps
            timezone: America/Los_Angeles
            app_path: ./apps
            install_pip_dependencies: false
            webapi:
              port: 9000
              address: "0.0.0.0"
              auth_token: "webapi-token"
              graphql:
                enabled: true
                auth_required: true
              webhooks:
                enabled: true
                auth_required: false
        """).strip()
    )
    return config_path


def test_config_print_minimal_yaml(minimal_config_file: Path, capsys) -> None:
    """Test printing a minimal config as YAML."""
    result = run_config_print(str(minimal_config_file), as_json=False)
    assert result == 0
    captured = capsys.readouterr()
    assert "app_suffix: _apps" in captured.out
    assert "timezone: America/New_York" in captured.out
    assert "app_path: ./apps" in captured.out


def test_config_print_minimal_json(minimal_config_file: Path, capsys) -> None:
    """Test printing a minimal config as JSON."""
    result = run_config_print(str(minimal_config_file), as_json=True)
    assert result == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["app_suffix"] == "_apps"
    assert data["timezone"] == "America/New_York"
    assert data["app_path"] == "./apps"
    assert data["install_pip_dependencies"] is False


def test_config_print_with_defaults(minimal_config_file: Path, capsys) -> None:
    """Test that defaults are materialized in the output."""
    result = run_config_print(str(minimal_config_file), as_json=False)
    assert result == 0
    captured = capsys.readouterr()
    # Check that optional defaults are included
    assert "hass_access_token:" in captured.out or "hass_access_token" in captured.out
    assert "webapi:" in captured.out


def test_config_print_redacts_hass_token(config_with_secrets: Path, capsys) -> None:
    """Test that hass_access_token is redacted."""
    result = run_config_print(str(config_with_secrets), as_json=False)
    assert result == 0
    captured = capsys.readouterr()
    # The token should be redacted
    assert "***redacted***" in captured.out
    # The actual token should NOT appear
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in captured.out


def test_config_print_redacts_webapi_token(config_with_secrets: Path, capsys) -> None:
    """Test that webapi auth_token is redacted."""
    result = run_config_print(str(config_with_secrets), as_json=False)
    assert result == 0
    captured = capsys.readouterr()
    # The token should be redacted
    assert "***redacted***" in captured.out
    # The actual token should NOT appear
    assert "my-super-secret-token" not in captured.out


def test_config_print_json_redacts_secrets(config_with_secrets: Path, capsys) -> None:
    """Test that secrets are redacted in JSON output."""
    result = run_config_print(str(config_with_secrets), as_json=True)
    assert result == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    # Check that token fields are redacted
    assert data["hass_access_token"] == "***redacted***"
    assert data["webapi"]["auth_token"] == "***redacted***"
    # The actual tokens should NOT appear
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in captured.out


def test_config_print_file_not_found() -> None:
    """Test error handling for missing config file."""
    result = run_config_print("/nonexistent/config.yml", as_json=False)
    assert result == 2


def test_config_print_invalid_yaml(tmp_path: Path) -> None:
    """Test error handling for invalid YAML."""
    config_path = tmp_path / "config.yml"
    config_path.write_text("invalid: yaml: file: syntax:")
    result = run_config_print(str(config_path), as_json=False)
    assert result == 2


def test_config_print_preserves_nested_config(config_with_webapi: Path, capsys) -> None:
    """Test that nested configuration is preserved."""
    result = run_config_print(str(config_with_webapi), as_json=True)
    assert result == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["webapi"]["port"] == 9000
    assert data["webapi"]["address"] == "0.0.0.0"  # noqa: S104 - asserting fixture value, not binding
    assert data["webapi"]["graphql"]["enabled"] is True
    assert data["webapi"]["webhooks"]["auth_required"] is False


def test_config_print_hass_url_visible(config_with_secrets: Path, capsys) -> None:
    """Test that hass_url is NOT redacted (it's not a secret)."""
    result = run_config_print(str(config_with_secrets), as_json=False)
    assert result == 0
    captured = capsys.readouterr()
    # hass_url should be visible
    assert "ws://localhost:8123/api/websocket" in captured.out
    # but the token should be redacted
    assert "***redacted***" in captured.out


def test_config_print_empty_token_not_redacted(tmp_path: Path, capsys) -> None:
    """Test that empty tokens are not redacted to ***redacted***."""
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        dedent("""
            app_suffix: _apps
            timezone: UTC
            app_path: ./apps
            install_pip_dependencies: false
            hass_access_token: null
        """).strip()
    )
    result = run_config_print(str(config_path), as_json=False)
    assert result == 0
    captured = capsys.readouterr()
    # null values should appear as null, not redacted
    assert "null" in captured.out or "hass_access_token: null" in captured.out


def test_config_print_various_secret_fields(tmp_path: Path, capsys) -> None:
    """Test that various secret-like fields are redacted."""
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        dedent("""
            app_suffix: _apps
            timezone: UTC
            app_path: ./apps
            install_pip_dependencies: false
            llm:
              provider: anthropic
              model: claude-3-5-sonnet-20241022
              api_key: "sk-ant-1234567890"
            notify:
              default: ntfy
              channels:
                ntfy:
                  type: ntfy
                  url: https://ntfy.sh
                  token: "secret-ntfy-token"
        """).strip()
    )
    result = run_config_print(str(config_path), as_json=True)
    assert result == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    # api_key and channel tokens should be redacted
    assert data["llm"]["api_key"] == "***redacted***"
    assert data["notify"]["channels"]["ntfy"]["token"] == "***redacted***"
    # Verify actual values don't appear
    assert "sk-ant-1234567890" not in captured.out
    assert "secret-ntfy-token" not in captured.out
