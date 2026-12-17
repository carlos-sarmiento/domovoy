"""Smoke tests for the domovoy CLI."""

from __future__ import annotations

import subprocess
import sys


def test_help_flag():
    """Test that 'domovoy --help' works."""
    result = subprocess.run(
        [sys.executable, "-m", "domovoy.cli", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "usage: domovoy" in result.stdout
    assert "Powerful asyncio automation platform" in result.stdout


def test_run_help():
    """Test that 'domovoy run --help' works."""
    result = subprocess.run(
        [sys.executable, "-m", "domovoy.cli", "run", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "domovoy run" in result.stdout
    assert "--config" in result.stdout


def test_secrets_help():
    """Test that 'domovoy secrets --help' works."""
    result = subprocess.run(
        [sys.executable, "-m", "domovoy.cli", "secrets", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "generate-key" in result.stdout
    assert "encrypt" in result.stdout


def test_secrets_generate_key():
    """Test that 'domovoy secrets generate-key' works."""
    result = subprocess.run(
        [sys.executable, "-m", "domovoy.cli", "secrets", "generate-key"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    # The key should be a non-empty base64-like string (Fernet keys are 44 chars)
    key = result.stdout.strip()
    assert len(key) == 44
    assert key.replace("=", "").replace("-", "").replace("_", "").isalnum()


def test_no_command_shows_help():
    """Test that invoking without a command shows help."""
    result = subprocess.run(
        [sys.executable, "-m", "domovoy.cli"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "usage: domovoy" in result.stdout


def test_missing_config_file():
    """Test that run with missing config file produces a clear error."""
    result = subprocess.run(
        [sys.executable, "-m", "domovoy.cli", "run", "--config", "/nonexistent/config.yml"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "Configuration file not found" in result.stderr


def test_main_function_return_codes(capsys):
    """Test that the main function returns proper exit codes."""
    from domovoy.cli import main

    # Test secrets generate-key (should return 0)
    exit_code = main(["secrets", "generate-key"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert len(captured.out.strip()) == 44  # Fernet key length
