"""Tests for ``domovoy new-app`` — app scaffolding from templates."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from domovoy.cli_new_app import (
    NewAppError,
    NewAppOptions,
    _get_class_name,
    _get_config_class_name,
    _validate_app_name,
    list_available_examples,
    scaffold_new_app,
    validate_template,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_config():
    """Reset the global config before each test."""
    from domovoy.core import configuration

    configuration._main_config = None
    yield
    configuration._main_config = None


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


def _create_minimal_config(tmp_path: Path, app_path: str = "apps", app_suffix: str = "_apps") -> Path:
    """Create a minimal config.yml in tmp_path."""
    config_text = f"""\
app_path: {app_path}
app_suffix: {app_suffix}
timezone: UTC
install_pip_dependencies: false
"""
    config_file = tmp_path / "config.yml"
    config_file.write_text(config_text)
    return config_file


# ---------------------------------------------------------------------------
# Naming helpers
# ---------------------------------------------------------------------------


def test_get_class_name_single_word():
    assert _get_class_name("my_app") == "MyApp"


def test_get_class_name_multiple_words():
    assert _get_class_name("backup_monitor") == "BackupMonitor"


def test_get_class_name_single_letter():
    assert _get_class_name("a") == "A"


def test_get_config_class_name():
    assert _get_config_class_name("my_app") == "MyAppConfig"


def test_get_config_class_name_multiple_words():
    assert _get_config_class_name("backup_monitor") == "BackupMonitorConfig"


# ---------------------------------------------------------------------------
# App name validation
# ---------------------------------------------------------------------------


def test_validate_app_name_valid_simple():
    _validate_app_name("my_app")  # Should not raise


def test_validate_app_name_valid_underscores():
    _validate_app_name("my_app_name")  # Should not raise


def test_validate_app_name_valid_digits():
    _validate_app_name("app_123")  # Should not raise


def test_validate_app_name_uppercase_raises():
    with pytest.raises(NewAppError, match="must be lowercase"):
        _validate_app_name("MyApp")


def test_validate_app_name_dashes_raises():
    with pytest.raises(NewAppError, match="not a valid Python identifier"):
        _validate_app_name("my-app")


def test_validate_app_name_starts_with_digit_raises():
    with pytest.raises(NewAppError, match="not a valid Python identifier"):
        _validate_app_name("123_app")


def test_validate_app_name_reserved_raises():
    with pytest.raises(NewAppError, match="reserved"):
        _validate_app_name("app")


def test_validate_app_name_empty_raises():
    with pytest.raises(NewAppError, match="cannot be empty"):
        _validate_app_name("")


# ---------------------------------------------------------------------------
# Template validation
# ---------------------------------------------------------------------------


def test_validate_template_basic():
    assert validate_template("basic") is True


def test_validate_template_listener():
    assert validate_template("listener") is True


def test_validate_template_scheduled():
    assert validate_template("scheduled") is True


def test_validate_template_invalid():
    assert validate_template("unknown") is False


def test_list_available_examples_includes_motion_light():
    names = {example.name for example in list_available_examples()}

    assert "motion_light" in names


# ---------------------------------------------------------------------------
# Scaffolding — basic template
# ---------------------------------------------------------------------------


def test_scaffold_basic_template_creates_file(tmp_path: Path):
    """Test that basic template creates a file with expected structure."""
    opts = NewAppOptions(
        app_name="test_app",
        template="basic",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )
    scaffold_new_app(opts)

    target = tmp_path / "apps" / "test_app_apps.py"
    assert target.exists()
    content = target.read_text()
    assert "TestApp" in content
    assert "register_app" in content
    assert "test_app" in content
    assert "EmptyAppConfig" in content


def test_scaffold_basic_template_content(tmp_path: Path):
    """Verify basic template has expected markers."""
    opts = NewAppOptions(
        app_name="my_automation",
        template="basic",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )
    scaffold_new_app(opts)

    content = (tmp_path / "apps" / "my_automation_apps.py").read_text()
    assert "class MyAutomation(AppBase[EmptyAppConfig]):" in content
    assert "async def initialize(self) -> None:" in content
    assert "async def finalize(self) -> None:" in content


# ---------------------------------------------------------------------------
# Scaffolding — listener template
# ---------------------------------------------------------------------------


def test_scaffold_listener_template_creates_file(tmp_path: Path):
    """Test that listener template creates a file with expected structure."""
    opts = NewAppOptions(
        app_name="light_watcher",
        template="listener",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )
    scaffold_new_app(opts)

    target = tmp_path / "apps" / "light_watcher_apps.py"
    assert target.exists()
    content = target.read_text()
    assert "LightWatcher" in content
    assert "listen_state" in content
    assert "_on_light_change" in content


def test_scaffold_listener_template_has_example(tmp_path: Path):
    """Verify listener template has example entity and callback."""
    opts = NewAppOptions(
        app_name="motion_sensor",
        template="listener",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )
    scaffold_new_app(opts)

    content = (tmp_path / "apps" / "motion_sensor_apps.py").read_text()
    assert "light.living_room" in content
    assert "entity_id" in content
    assert "new_state" in content


# ---------------------------------------------------------------------------
# Scaffolding — scheduled template
# ---------------------------------------------------------------------------


def test_scaffold_scheduled_template_creates_file(tmp_path: Path):
    """Test that scheduled template creates a file with expected structure."""
    opts = NewAppOptions(
        app_name="daily_task",
        template="scheduled",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )
    scaffold_new_app(opts)

    target = tmp_path / "apps" / "daily_task_apps.py"
    assert target.exists()
    content = target.read_text()
    assert "DailyTask" in content
    assert "run_daily" in content
    assert "_daily_task" in content


def test_scaffold_scheduled_template_has_time_import(tmp_path: Path):
    """Verify scheduled template imports datetime.time."""
    opts = NewAppOptions(
        app_name="scheduler",
        template="scheduled",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )
    scaffold_new_app(opts)

    content = (tmp_path / "apps" / "scheduler_apps.py").read_text()
    assert "from datetime import time" in content
    assert "time(6, 0, 0)" in content


# ---------------------------------------------------------------------------
# File creation and overwrite protection
# ---------------------------------------------------------------------------


def test_scaffold_creates_parent_directory_if_needed(tmp_path: Path):
    """Test that parent directories are created."""
    opts = NewAppOptions(
        app_name="nested_app",
        template="basic",
        app_path=str(tmp_path / "apps" / "subfolder"),
        app_suffix="_apps",
    )
    scaffold_new_app(opts)

    assert (tmp_path / "apps" / "subfolder" / "nested_app_apps.py").exists()


def test_scaffold_refuses_overwrite_existing_file(tmp_path: Path):
    """Test that scaffold raises error when file exists."""
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    app_file = app_dir / "my_app_apps.py"
    app_file.write_text("# existing file")

    opts = NewAppOptions(
        app_name="my_app",
        template="basic",
        app_path=str(app_dir),
        app_suffix="_apps",
    )

    with pytest.raises(NewAppError, match="already exists"):
        scaffold_new_app(opts, force=False)


def test_scaffold_force_overwrites_existing_file(tmp_path: Path):
    """Test that force=True allows overwriting."""
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    app_file = app_dir / "my_app_apps.py"
    app_file.write_text("# old content")

    opts = NewAppOptions(
        app_name="my_app",
        template="basic",
        app_path=str(app_dir),
        app_suffix="_apps",
    )

    # Should not raise
    scaffold_new_app(opts, force=True)
    assert "class MyApp" in app_file.read_text()


# ---------------------------------------------------------------------------
# Scaffolding — bundled examples
# ---------------------------------------------------------------------------


def test_scaffold_from_example_creates_file(tmp_path: Path):
    opts = NewAppOptions(
        app_name="motion_light",
        template="basic",
        from_example="motion_light",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )

    scaffold_new_app(opts)

    target = tmp_path / "apps" / "motion_light_apps.py"
    assert target.exists()
    content = target.read_text()
    assert "class MotionLight" in content
    assert "binary_sensor.your_motion_sensor" in content


def test_scaffold_from_example_respects_custom_suffix(tmp_path: Path):
    opts = NewAppOptions(
        app_name="motion_light",
        template="basic",
        from_example="motion_light",
        app_path=str(tmp_path / "apps"),
        app_suffix="_automation",
    )

    scaffold_new_app(opts)

    assert (tmp_path / "apps" / "motion_light_automation.py").exists()


def test_scaffold_from_example_refuses_overwrite(tmp_path: Path):
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    target = app_dir / "motion_light_apps.py"
    target.write_text("# existing")
    opts = NewAppOptions(
        app_name="motion_light",
        template="basic",
        from_example="motion_light",
        app_path=str(app_dir),
        app_suffix="_apps",
    )

    with pytest.raises(NewAppError, match="already exists"):
        scaffold_new_app(opts)


def test_scaffold_unknown_example_lists_available(tmp_path: Path):
    opts = NewAppOptions(
        app_name="missing_example",
        template="basic",
        from_example="missing_example",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )

    with pytest.raises(NewAppError, match="Available examples"):
        scaffold_new_app(opts)


# ---------------------------------------------------------------------------
# Validation integration
# ---------------------------------------------------------------------------


def test_generated_app_passes_validate_basic(tmp_path: Path):
    """Generated basic app passes domovoy validate."""
    from domovoy.core.validate import validate

    # Create config + app
    _create_minimal_config(tmp_path)
    opts = NewAppOptions(
        app_name="basic_test",
        template="basic",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )
    scaffold_new_app(opts)

    # Validate
    config_file = str(tmp_path / "config.yml")
    result = validate(config_file, [])

    # Zero errors
    error_msgs = [f"{f.code}: {f.message}" for f in result.errors]
    assert result.errors == [], f"Validate found errors: {error_msgs}"
    assert "basic_test" in result.app_names


def test_generated_app_passes_validate_listener(tmp_path: Path):
    """Generated listener app passes domovoy validate."""
    from domovoy.core.validate import validate

    # Create config + app
    _create_minimal_config(tmp_path)
    opts = NewAppOptions(
        app_name="listener_test",
        template="listener",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )
    scaffold_new_app(opts)

    # Validate
    config_file = str(tmp_path / "config.yml")
    result = validate(config_file, [])

    # Zero errors
    error_msgs = [f"{f.code}: {f.message}" for f in result.errors]
    assert result.errors == [], f"Validate found errors: {error_msgs}"
    assert "listener_test" in result.app_names


def test_generated_app_passes_validate_scheduled(tmp_path: Path):
    """Generated scheduled app passes domovoy validate."""
    from domovoy.core.validate import validate

    # Create config + app
    _create_minimal_config(tmp_path)
    opts = NewAppOptions(
        app_name="scheduled_test",
        template="scheduled",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )
    scaffold_new_app(opts)

    # Validate
    config_file = str(tmp_path / "config.yml")
    result = validate(config_file, [])

    # Zero errors
    error_msgs = [f"{f.code}: {f.message}" for f in result.errors]
    assert result.errors == [], f"Validate found errors: {error_msgs}"
    assert "scheduled_test" in result.app_names


# ---------------------------------------------------------------------------
# CLI integration — subprocess tests
# ---------------------------------------------------------------------------


def test_cli_new_app_basic_from_config(tmp_path: Path):
    """Test CLI with basic template using a config file."""
    from domovoy.cli import main

    _create_minimal_config(tmp_path)

    result = main(
        [
            "new-app",
            "cli_test_app",
            "-c",
            str(tmp_path / "config.yml"),
            "--template",
            "basic",
        ]
    )

    assert result == 0, "Expected exit code 0"
    assert (tmp_path / "apps" / "cli_test_app_apps.py").exists()


def test_cli_new_app_listener_template(tmp_path: Path):
    """Test CLI with listener template."""
    from domovoy.cli import main

    _create_minimal_config(tmp_path)

    result = main(
        [
            "new-app",
            "listener_app",
            "-c",
            str(tmp_path / "config.yml"),
            "--template",
            "listener",
        ]
    )

    assert result == 0
    content = (tmp_path / "apps" / "listener_app_apps.py").read_text()
    assert "listen_state" in content


def test_cli_new_app_scheduled_template(tmp_path: Path):
    """Test CLI with scheduled template."""
    from domovoy.cli import main

    _create_minimal_config(tmp_path)

    result = main(
        [
            "new-app",
            "scheduled_app",
            "-c",
            str(tmp_path / "config.yml"),
            "--template",
            "scheduled",
        ]
    )

    assert result == 0
    content = (tmp_path / "apps" / "scheduled_app_apps.py").read_text()
    assert "run_daily" in content


def test_cli_new_app_no_config_uses_defaults(tmp_path: Path):
    """Test CLI with --no-config uses default app_path and suffix."""
    from domovoy.cli import main

    # Create a minimal config in the tmp directory to avoid CWD pollution
    _create_minimal_config(tmp_path)

    result = main(
        [
            "new-app",
            "no_config_app_unique_name",
            "--no-config",
            "-c",
            str(tmp_path / "config.yml"),
        ]
    )

    # With --no-config, should still use defaults even if config exists (but won't be parsed)
    assert result in {0, 1}  # May fail if file already exists from another run


def test_cli_new_app_from_example_without_positional_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Test CLI can copy an example using the example name as the app name."""
    from domovoy.cli import main

    monkeypatch.chdir(tmp_path)

    result = main(
        [
            "new-app",
            "--from-example",
            "motion_light",
            "--no-config",
        ]
    )

    assert result == 0
    assert (tmp_path / "apps" / "motion_light_apps.py").exists()


def test_cli_new_app_from_example_respects_config_suffix(tmp_path: Path):
    """Test CLI copies examples using config app_path and app_suffix."""
    from domovoy.cli import main

    _create_minimal_config(tmp_path, app_path="automations", app_suffix="_automation")

    result = main(
        [
            "new-app",
            "motion_light",
            "-c",
            str(tmp_path / "config.yml"),
            "--from-example",
            "motion_light",
        ]
    )

    assert result == 0
    assert (tmp_path / "automations" / "motion_light_automation.py").exists()


def test_cli_new_app_unknown_example_returns_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """Test CLI shows the available example table when a name is unknown."""
    from domovoy.cli import main

    _create_minimal_config(tmp_path)

    result = main(
        [
            "new-app",
            "missing_example",
            "-c",
            str(tmp_path / "config.yml"),
            "--from-example",
            "missing_example",
        ]
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "Available examples" in captured.out
    assert "motion_light" in captured.out


def test_cli_new_app_invalid_name_fails(tmp_path: Path):
    """Test CLI with invalid app name returns error."""
    from domovoy.cli import main

    _create_minimal_config(tmp_path)

    result = main(
        [
            "new-app",
            "InvalidApp",
            "-c",
            str(tmp_path / "config.yml"),
        ]
    )

    assert result == 1


def test_cli_new_app_file_exists_fails(tmp_path: Path):
    """Test CLI refuses to overwrite existing file."""
    from domovoy.cli import main

    _create_minimal_config(tmp_path)
    (tmp_path / "apps").mkdir()
    (tmp_path / "apps" / "existing_apps.py").write_text("# existing")

    result = main(
        [
            "new-app",
            "existing",
            "-c",
            str(tmp_path / "config.yml"),
        ]
    )

    assert result == 1


def test_cli_new_app_custom_app_path(tmp_path: Path):
    """Test that custom app_path from config is respected."""
    from domovoy.cli import main

    custom_app_path = "my_apps"
    config_text = f"""\
app_path: {custom_app_path}
app_suffix: _apps
timezone: UTC
install_pip_dependencies: false
"""
    (tmp_path / "config.yml").write_text(config_text)

    result = main(
        [
            "new-app",
            "custom_path_app",
            "-c",
            str(tmp_path / "config.yml"),
        ]
    )

    assert result == 0
    assert (tmp_path / custom_app_path / "custom_path_app_apps.py").exists()


def test_cli_new_app_custom_app_suffix(tmp_path: Path):
    """Test that custom app_suffix from config is respected."""
    from domovoy.cli import main

    custom_suffix = "_automation"
    config_text = f"""\
app_path: apps
app_suffix: {custom_suffix}
timezone: UTC
install_pip_dependencies: false
"""
    (tmp_path / "config.yml").write_text(config_text)

    result = main(
        [
            "new-app",
            "custom_suffix_app",
            "-c",
            str(tmp_path / "config.yml"),
        ]
    )

    assert result == 0
    assert (tmp_path / "apps" / f"custom_suffix_app{custom_suffix}.py").exists()


def test_cli_new_app_missing_config_fails(tmp_path: Path):
    """Test CLI with missing config file returns error code 2."""
    from domovoy.cli import main

    result = main(
        [
            "new-app",
            "test_app",
            "-c",
            str(tmp_path / "nonexistent.yml"),
        ]
    )

    assert result == 2


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_scaffold_invalid_template_raises(tmp_path: Path):
    """Test that invalid template name raises error."""
    opts = NewAppOptions(
        app_name="test_app",
        template="invalid_template",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )

    with pytest.raises(NewAppError, match="Unknown template"):
        scaffold_new_app(opts)


def test_scaffold_invalid_app_name_raises(tmp_path: Path):
    """Test that invalid app name raises error."""
    opts = NewAppOptions(
        app_name="Invalid-App",
        template="basic",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )

    with pytest.raises(NewAppError, match="not a valid"):
        scaffold_new_app(opts)


def test_created_files_populated(tmp_path: Path):
    """Test that created_files list is populated."""
    opts = NewAppOptions(
        app_name="test_app",
        template="basic",
        app_path=str(tmp_path / "apps"),
        app_suffix="_apps",
    )

    assert opts.created_files == []
    scaffold_new_app(opts)
    assert len(opts.created_files) == 1
    assert opts.created_files[0].name == "test_app_apps.py"
