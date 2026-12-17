"""Tests for 'domovoy run-app' single-file app mode."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

import pytz
from serde.yaml import from_yaml

from domovoy.cli import _build_run_app_yaml, _detect_system_timezone, _suffix_for_single_file
from domovoy.core.configuration import MainConfig

# ---------------------------------------------------------------------------
# CLI surface
# ---------------------------------------------------------------------------


def test_run_app_help():
    """'domovoy run-app --help' works and documents the flags."""
    result = subprocess.run(
        [sys.executable, "-m", "domovoy.cli", "run-app", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "domovoy run-app" in result.stdout
    assert "app file" in result.stdout.lower()
    assert "--hass-url" in result.stdout
    assert "--hass-token" in result.stdout
    assert "--dry-run" in result.stdout


def test_run_app_missing_file():
    """run-app with a missing file produces a clear error and non-zero exit."""
    result = subprocess.run(
        [sys.executable, "-m", "domovoy.cli", "run-app", "/nonexistent/app.py"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "not found" in result.stderr.lower()


def test_run_app_directory_rejected():
    """run-app pointed at a directory produces a clear error."""
    with tempfile.TemporaryDirectory() as tmpdir:
        result = subprocess.run(
            [sys.executable, "-m", "domovoy.cli", "run-app", tmpdir],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0
        assert "not a file" in result.stderr.lower()


def test_run_app_missing_config_file():
    """run-app with --config pointing at a missing file errors cleanly."""
    with tempfile.TemporaryDirectory() as tmpdir:
        app_file = Path(tmpdir) / "example_apps.py"
        app_file.write_text("# empty app file\n")
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "domovoy.cli",
                "run-app",
                str(app_file),
                "--config",
                "/nonexistent/config.yml",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0
        assert "Configuration file not found" in result.stderr


# ---------------------------------------------------------------------------
# Suffix synthesis
# ---------------------------------------------------------------------------


def test_suffix_for_standard_apps_file():
    """A conventional *_apps.py file maps to its own stem, matching only itself."""
    assert _suffix_for_single_file("blink_apps.py") == "blink_apps"


def test_suffix_for_arbitrary_file():
    """A non-conventional file name maps to its stem."""
    assert _suffix_for_single_file("example.py") == "example"


def test_suffix_for_file_without_py_extension():
    """A file without .py is used as-is (discovery appends .py when matching)."""
    assert _suffix_for_single_file("weird_name") == "weird_name"


def test_suffix_matches_only_the_target_file():
    """The synthesized suffix must match FILE and not sibling app files."""
    suffix = _suffix_for_single_file("blink_apps.py")
    assert "blink_apps.py".endswith(f"{suffix}.py")
    assert not "other_apps.py".endswith(f"{suffix}.py")


# ---------------------------------------------------------------------------
# Synthesized config YAML
# ---------------------------------------------------------------------------


def test_build_run_app_yaml_minimal():
    """The synthesized YAML deserializes into a MainConfig with minimal defaults."""
    yaml_text = _build_run_app_yaml(
        app_suffix="example",
        app_path="/some/dir",
        timezone="UTC",
        hass_url=None,
        hass_token=None,
    )
    config = from_yaml(MainConfig, yaml_text)
    assert config.app_suffix == "example"
    assert config.app_path == "/some/dir"
    assert config.timezone == "UTC"
    assert config.install_pip_dependencies is False
    assert config.hass_enabled is False
    assert config.webapi.graphql.enabled is False
    assert config.webapi.webhooks.enabled is False
    assert config.dry_run is False


def test_build_run_app_yaml_with_hass():
    """--hass-url/--hass-token flow into the synthesized config and enable HA."""
    yaml_text = _build_run_app_yaml(
        app_suffix="heating_apps",
        app_path="/apps",
        timezone="America/New_York",
        hass_url="ws://home.local:8123/api/websocket",
        hass_token="token-123",
    )
    config = from_yaml(MainConfig, yaml_text)
    assert config.hass_url == "ws://home.local:8123/api/websocket"
    assert config.hass_access_token == "token-123"
    assert config.hass_enabled is True


def test_build_run_app_yaml_escapes_special_characters():
    """Paths and tokens with YAML-significant characters survive the round-trip."""
    yaml_text = _build_run_app_yaml(
        app_suffix="my: app",
        app_path='/dir with "quotes" and: colons',
        timezone="UTC",
        hass_url=None,
        hass_token="tok#en: {weird}",
    )
    config = from_yaml(MainConfig, yaml_text)
    assert config.app_suffix == "my: app"
    assert config.app_path == '/dir with "quotes" and: colons'
    assert config.hass_access_token == "tok#en: {weird}"


def test_detect_system_timezone_is_valid():
    """Timezone detection always returns a pytz-valid timezone name."""
    tz_name = _detect_system_timezone()
    pytz.timezone(tz_name)  # raises UnknownTimeZoneError if invalid


# ---------------------------------------------------------------------------
# Single-file discovery (collect-only, no engine)
# ---------------------------------------------------------------------------


def test_run_app_file_discovery():
    """A conventional *_apps.py file registers under its synthesized suffix."""
    from domovoy.core.collect import collect_registrations

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        app_file = tmp_path / "example_apps.py"
        app_file.write_text(
            """
from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app
from dataclasses import dataclass

@dataclass
class ExampleConfig(AppConfigBase):
    name: str = "default"

class ExampleApp(AppBase[ExampleConfig]):
    async def initialize(self):
        self.log.info("Example app initialized")

register_app(
    app_class=ExampleApp,
    app_name="example_single",
    config=ExampleConfig(),
)
""",
        )

        suffix = _suffix_for_single_file(app_file.name)
        collected = collect_registrations([str(app_file)], app_suffix=suffix)
        assert not collected.import_errors
        assert len(collected.apps) == 1
        assert collected.apps[0].app_name == "example_single"


def test_run_app_discovery_excludes_siblings():
    """The synthesized suffix discovers ONLY the target file, not sibling apps."""
    from domovoy.core.collect import collect_registrations

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        app_template = """
from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app
from dataclasses import dataclass

@dataclass
class Cfg{n}(AppConfigBase):
    pass

class App{n}(AppBase[Cfg{n}]):
    async def initialize(self):
        pass

register_app(app_class=App{n}, app_name="app_{n}", config=Cfg{n}())
"""
        target = tmp_path / "target_apps.py"
        target.write_text(app_template.format(n="target"))
        sibling = tmp_path / "sibling_apps.py"
        sibling.write_text(app_template.format(n="sibling"))

        suffix = _suffix_for_single_file(target.name)
        # Scanning the whole directory with the synthesized suffix must find
        # only the target file.
        collected = collect_registrations([str(tmp_path)], app_suffix=suffix)
        assert not collected.import_errors
        assert [a.app_name for a in collected.apps] == ["app_target"]


def test_run_app_with_custom_suffix():
    """A non-conventional file name registers under its stem-derived suffix."""
    from domovoy.core.collect import collect_registrations

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        app_file = tmp_path / "custom_app.py"
        app_file.write_text(
            """
from domovoy.applications import AppBase, AppConfigBase
from domovoy.applications.registration import register_app
from dataclasses import dataclass

@dataclass
class CustomConfig(AppConfigBase):
    pass

class CustomApp(AppBase[CustomConfig]):
    async def initialize(self):
        pass

register_app(
    app_class=CustomApp,
    app_name="custom_app",
    config=CustomConfig(),
)
""",
        )

        suffix = _suffix_for_single_file(app_file.name)
        collected = collect_registrations([str(app_file)], app_suffix=suffix)
        assert not collected.import_errors
        assert len(collected.apps) == 1
        assert collected.apps[0].app_name == "custom_app"
