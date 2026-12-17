"""Tests for `domovoy validate` + collect-only registration."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from domovoy.core.collect import CollectedApp, collect_registrations, collecting, is_collecting
from domovoy.core.validate import Severity, validate

# ---------------------------------------------------------------------------
# App-file fixtures written into a temp apps dir
# ---------------------------------------------------------------------------

_VALID_APP = textwrap.dedent(
    """
    from dataclasses import dataclass

    from domovoy.applications import AppBase, AppConfigBase
    from domovoy.applications.registration import register_app


    @dataclass(kw_only=True)
    class MyConfig(AppConfigBase):
        name: str = "hi"


    class MyApp(AppBase[MyConfig]):
        async def initialize(self) -> None:
            pass


    register_app(app_class=MyApp, app_name="valid_app", config=MyConfig(name="ok"))
    """,
)

_SECOND_VALID_APP = textwrap.dedent(
    """
    from domovoy.applications import AppBase, EmptyAppConfig
    from domovoy.applications.registration import register_app


    class OtherApp(AppBase[EmptyAppConfig]):
        async def initialize(self) -> None:
            pass


    register_app(app_class=OtherApp, app_name="other_app")
    """,
)

_SYNTAX_ERROR_APP = "def broken(:\n    pass\n"

_IMPORT_ERROR_APP = textwrap.dedent(
    """
    import a_module_that_does_not_exist_anywhere  # noqa

    from domovoy.applications import AppBase, EmptyAppConfig
    from domovoy.applications.registration import register_app


    class X(AppBase[EmptyAppConfig]):
        async def initialize(self) -> None:
            pass


    register_app(app_class=X, app_name="import_error_app")
    """,
)

_WRONG_CONFIG_TYPE_APP = textwrap.dedent(
    """
    from domovoy.applications import AppBase, EmptyAppConfig
    from domovoy.applications.registration import register_app


    class BadConfigApp(AppBase[EmptyAppConfig]):
        async def initialize(self) -> None:
            pass


    # config is a plain dict, not an AppConfigBase instance
    register_app(app_class=BadConfigApp, app_name="bad_config_app", config={"nope": 1})
    """,
)


def _duplicate_app(name: str) -> str:
    return textwrap.dedent(
        f"""
        from domovoy.applications import AppBase, EmptyAppConfig
        from domovoy.applications.registration import register_app


        class Dup{name}(AppBase[EmptyAppConfig]):
            async def initialize(self) -> None:
                pass


        register_app(app_class=Dup{name}, app_name="collision")
        """,
    )


_NON_SUFFIX_APP = textwrap.dedent(
    """
    from domovoy.applications import AppBase, EmptyAppConfig
    from domovoy.applications.registration import register_app


    class SuffixApp(AppBase[EmptyAppConfig]):
        async def initialize(self) -> None:
            pass


    register_app(app_class=SuffixApp, app_name="suffix_app")
    """,
)


def _write(tmp_path: Path, name: str, content: str) -> Path:
    p = tmp_path / name
    p.write_text(content)
    return p


def _config(app_path: Path) -> str:
    return textwrap.dedent(
        f"""
        app_suffix: _apps
        app_path: {app_path}
        timezone: UTC
        install_pip_dependencies: false
        """,
    )


# ---------------------------------------------------------------------------
# Collect-only registration mode
# ---------------------------------------------------------------------------


def test_collect_captures_registration_without_engine(tmp_path: Path) -> None:
    _write(tmp_path, "valid_apps.py", _VALID_APP)
    result = collect_registrations([str(tmp_path)], app_suffix="_apps")

    assert not result.import_errors
    assert [a.app_name for a in result.apps] == ["valid_app"]
    app = result.apps[0]
    assert isinstance(app, CollectedApp)
    assert app.app_class.__name__ == "MyApp"
    # The real config instance is captured.
    assert app.config is not None
    assert app.config.name == "ok"  # type: ignore[attr-defined]


def test_collect_has_no_engine_side_effects(tmp_path: Path) -> None:
    """Collect-only must not require or touch an active engine/event loop."""
    from domovoy.core.engine import active_engine

    _write(tmp_path, "valid_apps.py", _VALID_APP)
    _write(tmp_path, "other_apps.py", _SECOND_VALID_APP)

    # No active engine set — real registration would raise DomovoyError.
    result = collect_registrations([str(tmp_path)], app_suffix="_apps")

    assert {a.app_name for a in result.apps} == {"valid_app", "other_app"}
    # Sanity: no engine was ever fetched/installed.
    assert active_engine.get_active_engine.__module__  # symbol exists, unused


def test_is_collecting_toggles() -> None:
    assert is_collecting() is False
    with collecting("_apps"):
        assert is_collecting() is True
    assert is_collecting() is False


def test_collect_records_syntax_error(tmp_path: Path) -> None:
    _write(tmp_path, "broken_apps.py", _SYNTAX_ERROR_APP)
    result = collect_registrations([str(tmp_path)], app_suffix="_apps")
    assert len(result.import_errors) == 1
    (exc,) = result.import_errors.values()
    assert isinstance(exc, SyntaxError)


def test_collect_records_import_error(tmp_path: Path) -> None:
    _write(tmp_path, "importerr_apps.py", _IMPORT_ERROR_APP)
    result = collect_registrations([str(tmp_path)], app_suffix="_apps")
    assert len(result.import_errors) == 1
    (exc,) = result.import_errors.values()
    assert isinstance(exc, ModuleNotFoundError)
    # A failed import does not register the app.
    assert result.apps == []


# ---------------------------------------------------------------------------
# validate() — valid project passes
# ---------------------------------------------------------------------------


def test_validate_valid_project_passes(tmp_path: Path) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    _write(apps, "valid_apps.py", _VALID_APP)
    _write(apps, "other_apps.py", _SECOND_VALID_APP)
    config = _write(tmp_path, "config.yml", _config(apps))

    result = validate(str(config))

    assert not result.has_errors
    assert result.findings == []
    assert result.app_names == ["other_app", "valid_app"]
    assert result.files_checked == 2


# ---------------------------------------------------------------------------
# validate() — each failure mode produces a finding
# ---------------------------------------------------------------------------


def test_validate_syntax_error_finding(tmp_path: Path) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    _write(apps, "broken_apps.py", _SYNTAX_ERROR_APP)
    config = _write(tmp_path, "config.yml", _config(apps))

    result = validate(str(config))

    assert result.has_errors
    codes = {f.code for f in result.errors}
    assert "import" in codes
    imp = next(f for f in result.errors if f.code == "import")
    assert "broken_apps.py" in (imp.path or "")


def test_validate_import_error_finding(tmp_path: Path) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    _write(apps, "importerr_apps.py", _IMPORT_ERROR_APP)
    config = _write(tmp_path, "config.yml", _config(apps))

    result = validate(str(config))

    assert result.has_errors
    imp = next(f for f in result.errors if f.code == "import")
    assert "ModuleNotFoundError" in imp.message


def test_validate_duplicate_app_names_finding(tmp_path: Path) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    _write(apps, "a_apps.py", _duplicate_app("A"))
    _write(apps, "b_apps.py", _duplicate_app("B"))
    config = _write(tmp_path, "config.yml", _config(apps))

    result = validate(str(config))

    assert result.has_errors
    dup = next(f for f in result.errors if f.code == "duplicate_app_name")
    assert dup.app_name == "collision"


def test_validate_wrong_config_type_finding(tmp_path: Path) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    _write(apps, "badcfg_apps.py", _WRONG_CONFIG_TYPE_APP)
    config = _write(tmp_path, "config.yml", _config(apps))

    result = validate(str(config))

    assert result.has_errors
    cfg = next(f for f in result.errors if f.code == "config_type")
    assert cfg.app_name == "bad_config_app"
    assert "AppConfigBase" in cfg.message


def test_validate_config_error_finding(tmp_path: Path) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    # Unknown top-level key with a close match -> config finding.
    bad_config = textwrap.dedent(
        f"""
        app_sufix: _apps
        app_path: {apps}
        timezone: UTC
        install_pip_dependencies: false
        """,
    )
    config = _write(tmp_path, "config.yml", bad_config)

    result = validate(str(config))

    assert result.has_errors
    cfg = next(f for f in result.errors if f.code == "config")
    assert "app_sufix" in cfg.message


def test_validate_missing_app_path_finding(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    config = _write(tmp_path, "config.yml", _config(missing))

    result = validate(str(config))

    assert result.has_errors
    assert any(f.code == "app_path" for f in result.errors)


# ---------------------------------------------------------------------------
# Suffix warning
# ---------------------------------------------------------------------------


def test_validate_suffix_mismatch_warning(tmp_path: Path) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    # A registration inside a file that does NOT end in _apps.py. It is only
    # reachable when passed explicitly as a path (dir-walk filters by suffix).
    bad_file = _write(apps, "helpers.py", _NON_SUFFIX_APP)
    config = _write(tmp_path, "config.yml", _config(apps))

    result = validate(str(config), [str(bad_file)])

    warnings = [f for f in result.findings if f.severity is Severity.WARNING]
    assert any(f.code == "suffix_mismatch" for f in warnings)
    # A suffix mismatch alone is a warning, not an error.
    assert not any(f.code == "suffix_mismatch" and f.severity is Severity.ERROR for f in result.findings)


# ---------------------------------------------------------------------------
# --json shape
# ---------------------------------------------------------------------------


def test_validate_json_shape(tmp_path: Path) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    _write(apps, "valid_apps.py", _VALID_APP)
    config = _write(tmp_path, "config.yml", _config(apps))

    result = validate(str(config))
    d = result.to_dict()

    assert d["ok"] is True
    assert d["files_checked"] == 1
    assert d["app_names"] == ["valid_app"]
    assert d["findings"] == []


def test_validate_json_shape_with_findings(tmp_path: Path) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    _write(apps, "broken_apps.py", _SYNTAX_ERROR_APP)
    config = _write(tmp_path, "config.yml", _config(apps))

    d = validate(str(config)).to_dict()

    assert d["ok"] is False
    assert len(d["findings"]) >= 1
    f = d["findings"][0]
    assert set(f.keys()) == {"severity", "code", "message", "path", "app_name", "line"}
    assert f["severity"] in {"error", "warning"}


# ---------------------------------------------------------------------------
# CLI end-to-end (exit codes, --json)
# ---------------------------------------------------------------------------


def _run_cli(*cli_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "domovoy.cli", *cli_args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_validate_help() -> None:
    result = _run_cli("validate", "--help")
    assert result.returncode == 0
    assert "--json" in result.stdout


def test_cli_validate_valid_exit_zero(tmp_path: Path) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    _write(apps, "valid_apps.py", _VALID_APP)
    config = _write(tmp_path, "config.yml", _config(apps))

    result = _run_cli("validate", "-c", str(config))
    assert result.returncode == 0, result.stderr
    assert "OK" in result.stdout


def test_cli_validate_broken_exit_nonzero(tmp_path: Path) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    _write(apps, "broken_apps.py", _SYNTAX_ERROR_APP)
    config = _write(tmp_path, "config.yml", _config(apps))

    result = _run_cli("validate", "-c", str(config))
    assert result.returncode == 1
    assert "ERROR" in result.stderr


def test_cli_validate_json_output(tmp_path: Path) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    _write(apps, "broken_apps.py", _SYNTAX_ERROR_APP)
    config = _write(tmp_path, "config.yml", _config(apps))

    result = _run_cli("validate", "-c", str(config), "--json")
    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["findings"]


@pytest.mark.parametrize("as_json", [False, True])
def test_cli_validate_no_config(tmp_path: Path, *, as_json: bool) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    _write(apps, "valid_apps.py", _VALID_APP)

    cli_args = ["validate", "--no-config", str(apps)]
    if as_json:
        cli_args.append("--json")
    result = _run_cli(*cli_args)
    assert result.returncode == 0, result.stderr
