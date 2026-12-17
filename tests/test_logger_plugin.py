from __future__ import annotations

import inspect

import domovoy.plugins.logger as logger_module
from domovoy.plugins.logger import LoggerCallbackRegistration, LoggerPlugin, LogLevels


class TestMinimumLogLevelNaming:
    """Verify the typo fix: minimim_log_level -> minimum_log_level."""

    def test_listen_log_parameter_uses_correct_spelling(self):
        """The listen_log method parameter should be 'minimum_log_level', not 'minimim_log_level'."""
        sig = inspect.signature(LoggerPlugin.listen_log)
        param_names = list(sig.parameters.keys())

        assert "minimum_log_level" in param_names
        assert "minimim_log_level" not in param_names

    def test_dataclass_field_uses_correct_spelling(self):
        """LoggerCallbackRegistration.minimum_log_level should exist with correct spelling."""
        reg = LoggerCallbackRegistration(
            id="test",
            callback=None,  # type: ignore[arg-type]
            minimum_log_level=LogLevels.INFO,
        )
        assert reg.minimum_log_level == LogLevels.INFO

    def test_no_minimim_typo_in_module_source(self):
        """The source code should contain no remaining instances of the 'minimim' typo."""
        source = inspect.getsource(logger_module)
        assert "minimim" not in source


class TestLogLevelsEnum:
    """Verify LogLevels enum values are correct."""

    def test_log_level_ordering(self):
        assert LogLevels.NOTSET.value < LogLevels.DEBUG.value
        assert LogLevels.DEBUG.value < LogLevels.INFO.value
        assert LogLevels.INFO.value < LogLevels.WARNING.value
        assert LogLevels.WARNING.value < LogLevels.ERROR.value
        assert LogLevels.ERROR.value < LogLevels.CRITICAL.value
