"""Shared test helpers used across multiple test modules.

Keeping AppWrapper construction in one place means a signature change only
needs to be updated here, rather than in every test file that builds wrappers.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from domovoy.core.app_infra import AppStatus, AppWrapper


def build_app_wrapper(*, status: AppStatus = AppStatus.RUNNING) -> AppWrapper:
    """Build a minimal AppWrapper for use in plugin and callback tests."""
    return AppWrapper(
        config=MagicMock(),
        app_name="test_app",
        filepath="/test/path.py",
        module_name="test_module",
        class_name="TestApp",
        status=status,
        logging_config_name="test",
        app_name_for_logs="TestApp.test_app",
    )
