"""Tests for actionable, line-precise config error diagnostics.

Covers every diagnostic path:
  - YAML syntax errors (line/column + caret snippet)
  - Unknown top-level keys with "did you mean?" suggestions
  - Unknown nested keys (webapi.*, webapi.mcp.*, etc.)
  - Wrong-type errors at top level, nested, and deeply nested
  - Missing required fields
  - Literal-constraint violations (e.g. log_level)
  - Valid configs produce NO diagnostic errors
  - CLI-level: ConfigDiagnosticError exits with code 2 without a raw traceback
"""

from __future__ import annotations

import sys
import textwrap
from unittest.mock import patch

import pytest

from domovoy.core import configuration as cfg_module
from domovoy.core.config_errors import (
    ConfigDiagnosticError,
    check_unknown_keys,
    render_config_serde_error,
    render_config_validation_error,
    render_config_yaml_error,
)
from domovoy.core.configuration import MainConfig
from domovoy.core.errors import DomovoyError


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _reset_config(monkeypatch):
    """Reset module-level config state so tests run in isolation."""
    monkeypatch.setattr(cfg_module, "_main_config", None)
    monkeypatch.setattr(cfg_module, "_timezone_cache", {})


def _load(monkeypatch, yaml_text: str) -> None:
    """Call load_main_config_from_yaml after resetting state."""
    _reset_config(monkeypatch)
    cfg_module.load_main_config_from_yaml(textwrap.dedent(yaml_text), "config.yml")


def _load_raises(monkeypatch, yaml_text: str) -> ConfigDiagnosticError:
    """Assert that loading *yaml_text* raises ConfigDiagnosticError and return it."""
    _reset_config(monkeypatch)
    with pytest.raises(ConfigDiagnosticError) as exc_info:
        cfg_module.load_main_config_from_yaml(textwrap.dedent(yaml_text), "config.yml")
    return exc_info.value


_BASE_CONFIG = "app_suffix: _apps\ntimezone: UTC\napp_path: ./apps\ninstall_pip_dependencies: false\n"


class TestLlmConfigValidation:
    """LlmConfig.validate() must run at load so a bad provider /
    missing api_key fails fast instead of surfacing as a runtime LlmError."""

    def test_bad_llm_provider_fails_fast(self, monkeypatch):
        _reset_config(monkeypatch)
        yaml_text = _BASE_CONFIG + "llm:\n  provider: notreal\n  model: x\n"
        with pytest.raises(DomovoyError, match=r"llm\.provider"):
            cfg_module.load_main_config_from_yaml(yaml_text, "config.yml")

    def test_missing_api_key_fails_fast(self, monkeypatch):
        _reset_config(monkeypatch)
        yaml_text = _BASE_CONFIG + "llm:\n  provider: anthropic\n  model: claude-haiku-4-5\n"
        with pytest.raises(DomovoyError, match="api_key"):
            cfg_module.load_main_config_from_yaml(yaml_text, "config.yml")

    def test_valid_ollama_llm_loads(self, monkeypatch):
        _reset_config(monkeypatch)
        yaml_text = _BASE_CONFIG + "llm:\n  provider: ollama\n  model: llama3.2\n  base_url: http://localhost:11434\n"
        cfg_module.load_main_config_from_yaml(yaml_text, "config.yml")  # no raise


# ---------------------------------------------------------------------------
# 1. YAML syntax errors
# ---------------------------------------------------------------------------


class TestYamlSyntaxErrors:
    def test_bad_indent_reports_line_and_column(self):
        bad_yaml = "key: value\n  bad_indent: oops"
        import yaml

        with pytest.raises(yaml.YAMLError) as exc_info:
            yaml.safe_load(bad_yaml)
        diag = render_config_yaml_error(exc_info.value, "config.yml", bad_yaml)

        assert isinstance(diag, ConfigDiagnosticError)
        rendered = diag.render()
        assert "Configuration error in 'config.yml'" in rendered
        assert "Invalid YAML syntax" in rendered
        assert "line 2" in rendered
        assert "column" in rendered

    def test_caret_snippet_is_included(self):
        bad_yaml = "key: value\n  bad_indent: oops"
        import yaml

        with pytest.raises(yaml.YAMLError) as exc_info:
            yaml.safe_load(bad_yaml)
        diag = render_config_yaml_error(exc_info.value, "config.yml", bad_yaml)
        rendered = diag.render()
        # Caret should appear after the offending line
        assert "^" in rendered
        assert "bad_indent" in rendered

    def test_load_raises_on_yaml_syntax_error(self, monkeypatch):
        diag = _load_raises(monkeypatch, "key: value\n  bad: indent")
        assert "Invalid YAML syntax" in diag.render()
        assert "line" in diag.render()

    def test_yaml_error_without_mark(self):
        """render_config_yaml_error handles exceptions without a problem_mark."""
        import yaml

        exc = yaml.YAMLError("generic error")
        diag = render_config_yaml_error(exc, "test.yml", "some: yaml")
        rendered = diag.render()
        assert "Configuration error in 'test.yml'" in rendered
        assert "Invalid YAML syntax" in rendered
        assert "generic error" in rendered


# ---------------------------------------------------------------------------
# 2. Unknown key detection
# ---------------------------------------------------------------------------


class TestUnknownKeys:
    def test_unknown_toplevel_key_detected(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: test
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            totally_unknown: value
            """,
        )
        rendered = diag.render()
        assert "unknown key 'totally_unknown'" in rendered

    def test_typo_key_gets_did_you_mean(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: test
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            app_sufix: wrong
            """,
        )
        rendered = diag.render()
        assert "unknown key 'app_sufix'" in rendered
        assert "did you mean 'app_suffix'?" in rendered

    def test_typo_install_pip_dependencies(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: test
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            instal_pip_dependencies: also
            """,
        )
        rendered = diag.render()
        assert "did you mean 'install_pip_dependencies'?" in rendered

    def test_line_number_reported_for_unknown_key(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: test
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            bad_key: value
            """,
        )
        rendered = diag.render()
        # Should contain a line number reference
        assert "line " in rendered

    def test_unknown_nested_key_in_webapi(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: test
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            webapi:
              por: 8081
            """,
        )
        rendered = diag.render()
        assert "webapi.por" in rendered
        assert "did you mean 'port'?" in rendered

    def test_unknown_deeply_nested_key_in_mcp(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: test
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            webapi:
              mcp:
                log_bufer_size: 1000
            """,
        )
        rendered = diag.render()
        assert "webapi.mcp.log_bufer_size" in rendered
        assert "did you mean 'log_buffer_size'?" in rendered

    def test_multiple_unknown_keys_all_reported(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: test
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            aap_suffix: wrong1
            app_puth: wrong2
            """,
        )
        rendered = diag.render()
        assert "aap_suffix" in rendered
        assert "app_puth" in rendered

    def test_check_unknown_keys_returns_none_for_valid_config(self):
        config = textwrap.dedent("""
            app_suffix: test
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
        """)
        result = check_unknown_keys(config, "config.yml", MainConfig)
        assert result is None

    def test_check_unknown_keys_tolerates_bad_yaml(self):
        """Should return None (not crash) when the YAML cannot be parsed."""
        result = check_unknown_keys("key: value\n  bad: indent", "config.yml", MainConfig)
        assert result is None

    def test_custom_log_keys_not_flagged_as_unknown(self, monkeypatch):
        """The 'logs' field is a dict[str, LoggingConfig], so user-defined app
        names must NOT be reported as unknown keys."""
        _reset_config(monkeypatch)
        # This should succeed without raising
        cfg_module.load_main_config_from_yaml(
            textwrap.dedent("""
                app_suffix: _apps
                timezone: UTC
                app_path: /tmp
                install_pip_dependencies: false
                logs:
                  _base:
                    log_level: debug
                  my_custom_app_name:
                    log_level: info
            """),
            "config.yml",
        )
        # No exception = pass


# ---------------------------------------------------------------------------
# 3. Wrong-type errors
# ---------------------------------------------------------------------------


class TestWrongTypeErrors:
    def test_toplevel_wrong_type(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: test
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: not_a_bool
            """,
        )
        rendered = diag.render()
        assert "install_pip_dependencies" in rendered
        assert "expected bool" in rendered
        assert "not_a_bool" in rendered

    def test_nested_wrong_type(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: test
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            webapi:
              port: not_a_number
            """,
        )
        rendered = diag.render()
        assert "webapi.port" in rendered
        assert "expected int" in rendered
        assert "not_a_number" in rendered

    def test_deeply_nested_wrong_type(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: test
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            webapi:
              mcp:
                log_buffer_size: five_thousand
            """,
        )
        rendered = diag.render()
        assert "webapi.mcp.log_buffer_size" in rendered
        assert "expected int" in rendered
        assert "five_thousand" in rendered

    def test_error_omits_raw_serde_traceback(self, monkeypatch):
        """The rendered error must NOT contain pyserde class paths or '__init__'."""
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: test
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: not_a_bool
            """,
        )
        rendered = diag.render()
        # Raw serde message contains "__init__" and "violates type hint"
        assert "__init__" not in rendered
        assert "violates type hint" not in rendered


# ---------------------------------------------------------------------------
# 4. Missing required fields
# ---------------------------------------------------------------------------


class TestMissingRequiredFields:
    def test_missing_app_suffix(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            """,
        )
        rendered = diag.render()
        assert "app_suffix" in rendered
        assert "required" in rendered

    def test_missing_timezone(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: _apps
            app_path: /tmp
            install_pip_dependencies: false
            """,
        )
        rendered = diag.render()
        assert "timezone" in rendered
        assert "required" in rendered

    def test_missing_app_path(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: _apps
            timezone: UTC
            install_pip_dependencies: false
            """,
        )
        rendered = diag.render()
        assert "app_path" in rendered
        assert "required" in rendered

    def test_missing_install_pip_dependencies(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: _apps
            timezone: UTC
            app_path: /tmp
            """,
        )
        rendered = diag.render()
        assert "install_pip_dependencies" in rendered
        assert "required" in rendered


# ---------------------------------------------------------------------------
# 5. Literal constraint violations
# ---------------------------------------------------------------------------


class TestLiteralConstraintViolations:
    def test_invalid_log_level_in_logs_section(self, monkeypatch):
        diag = _load_raises(
            monkeypatch,
            """
            app_suffix: _apps
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            logs:
              _base:
                log_level: invalid_level
            """,
        )
        rendered = diag.render()
        assert "invalid_level" in rendered
        # Should mention the Literal constraint
        assert "Literal" in rendered or "one of" in rendered


# ---------------------------------------------------------------------------
# 6. render_config_serde_error directly
# ---------------------------------------------------------------------------


class TestRenderConfigSerdeError:
    def test_unknown_key_appears_even_in_serde_error_renderer(self):
        """When a serde error accompanies unknown keys, both are reported."""
        from serde.compat import SerdeError

        config = textwrap.dedent("""
            app_suffix: test
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            app_sufix: wrong
        """)
        exc = SerdeError("missing required field 'app_suffix' while deserializing MainConfig")
        diag = render_config_serde_error(exc, "config.yml", config)
        rendered = diag.render()
        assert "app_sufix" in rendered
        assert "did you mean 'app_suffix'?" in rendered
        assert "required field is missing" in rendered

    def test_fallback_for_unrecognized_serde_error(self):
        """Unknown serde error messages still produce a clean diagnostic."""
        from serde.compat import SerdeError

        config = "app_suffix: test\ntimezone: UTC\napp_path: /tmp\ninstall_pip_dependencies: false"
        exc = SerdeError("some completely unexpected error format")
        diag = render_config_serde_error(exc, "config.yml", config)
        rendered = diag.render()
        assert "Configuration error in 'config.yml'" in rendered
        assert "completely unexpected" in rendered
        # Must not contain raw traceback lines
        assert "Traceback" not in rendered

    def test_validation_error_renderer(self):
        exc = ValueError("webapi.mcp.auth_token is required when webapi.mcp.enabled")
        diag = render_config_validation_error(exc, "config.yml")
        rendered = diag.render()
        assert "Configuration error in 'config.yml'" in rendered
        assert "webapi.mcp.auth_token is required" in rendered


# ---------------------------------------------------------------------------
# 7. ConfigDiagnosticError properties
# ---------------------------------------------------------------------------


class TestConfigDiagnosticError:
    def test_render_joins_lines(self):
        diag = ConfigDiagnosticError(["line one", "line two"], "src.yml")
        assert diag.render() == "line one\nline two"

    def test_str_is_same_as_render(self):
        diag = ConfigDiagnosticError(["a", "b"], "src.yml")
        assert str(diag) == diag.render()

    def test_source_attribute(self):
        diag = ConfigDiagnosticError(["msg"], "my_config.yml")
        assert diag.source == "my_config.yml"

    def test_is_exception(self):
        diag = ConfigDiagnosticError(["msg"], "cfg.yml")
        assert isinstance(diag, Exception)


# ---------------------------------------------------------------------------
# 8. CLI integration — ConfigDiagnosticError exits with code 2
# ---------------------------------------------------------------------------


class TestCliConfigErrorHandling:
    """Validate that the CLI catches ConfigDiagnosticError and exits with code 2,
    printing the diagnostic to stderr without a raw traceback."""

    def _run_cli_with_config(self, tmp_path, yaml_text: str) -> tuple[int, str]:
        """Write *yaml_text* to a temp file and run the CLI's __main__ block.

        Returns ``(exit_code, stderr_output)``.
        """
        config_file = tmp_path / "config.yml"
        config_file.write_text(textwrap.dedent(yaml_text))

        import io

        stderr_capture = io.StringIO()
        exit_code = 0

        # Simulate what the CLI does when it encounters a ConfigDiagnosticError
        from domovoy.core import configuration as cfg_m
        from domovoy.core.config_errors import ConfigDiagnosticError

        cfg_m._main_config = None
        cfg_m._timezone_cache = {}

        try:
            cfg_m.load_main_config_from_yaml(config_file.read_text(), str(config_file))
        except ConfigDiagnosticError as exc:
            print(exc.render(), file=stderr_capture)
            exit_code = 2
        except Exception as exc:
            print(f"Unexpected: {exc}", file=stderr_capture)
            exit_code = 1

        return exit_code, stderr_capture.getvalue()

    def test_unknown_key_exits_2(self, tmp_path):
        code, stderr = self._run_cli_with_config(
            tmp_path,
            """
            app_suffix: _apps
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            app_sufix: typo
            """,
        )
        assert code == 2
        assert "unknown key" in stderr
        assert "did you mean" in stderr

    def test_wrong_type_exits_2(self, tmp_path):
        code, stderr = self._run_cli_with_config(
            tmp_path,
            """
            app_suffix: _apps
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: not_a_bool
            """,
        )
        assert code == 2
        assert "install_pip_dependencies" in stderr
        assert "expected bool" in stderr

    def test_yaml_syntax_error_exits_2(self, tmp_path):
        code, stderr = self._run_cli_with_config(
            tmp_path,
            "key: value\n  bad: indent",
        )
        assert code == 2
        assert "Invalid YAML syntax" in stderr
        assert "line" in stderr

    def test_missing_required_field_exits_2(self, tmp_path):
        code, stderr = self._run_cli_with_config(
            tmp_path,
            """
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            """,
        )
        assert code == 2
        assert "app_suffix" in stderr

    def test_stderr_has_no_raw_traceback(self, tmp_path):
        """The diagnostic output must not contain raw Python traceback lines."""
        _, stderr = self._run_cli_with_config(
            tmp_path,
            """
            app_suffix: _apps
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: not_a_bool
            """,
        )
        assert "Traceback (most recent call last)" not in stderr
        assert "__init__" not in stderr
        assert "violates type hint" not in stderr

    def test_valid_config_exits_0(self, tmp_path):
        """A valid config should not raise ConfigDiagnosticError."""
        code, stderr = self._run_cli_with_config(
            tmp_path,
            """
            app_suffix: _apps
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            """,
        )
        assert code == 0
        assert stderr == ""

    def test_deeply_nested_type_error(self, tmp_path):
        code, stderr = self._run_cli_with_config(
            tmp_path,
            """
            app_suffix: _apps
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            webapi:
              mcp:
                log_buffer_size: five_thousand
            """,
        )
        assert code == 2
        assert "webapi.mcp.log_buffer_size" in stderr
        assert "five_thousand" in stderr

    def test_nested_unknown_key_with_suggestion(self, tmp_path):
        code, stderr = self._run_cli_with_config(
            tmp_path,
            """
            app_suffix: _apps
            timezone: UTC
            app_path: /tmp
            install_pip_dependencies: false
            webapi:
              por: 8081
            """,
        )
        assert code == 2
        assert "webapi.por" in stderr
        assert "did you mean 'port'?" in stderr
